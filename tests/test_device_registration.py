"""
File: test_device_registration.py
Description: Unit tests for DeviceRegistrationService (registerable catalog
             listing, register-and-commit with Location write-back), the
             dynamic 1..MAX_LOCKER_SLOT ceiling on register/move, and
             permanent device deletion (Plan 08): the row leaves SQLite with
             slot and tag immediately reusable, transaction history survives
             via device snapshots, a borrowed unit logs a synthetic return,
             armed tag binds for the device are cancelled, and the Excel
             Location cell is cleared or queued for retry.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_device_registration.py -v
"""

from types import SimpleNamespace

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

import smart_locker.api.app_context as ctx_module
from smart_locker.api.app_context import PendingTagBind
from smart_locker.database.models import (
    Device,
    DeviceStatus,
    TransactionLog,
    TransactionType,
)
from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.domain.identifiers import pm_match_key
from smart_locker.services.device_registration import (
    AlreadyRegistered,
    CatalogUnavailable,
    DeviceNotFound,
    DeviceRegistrationService,
    InvalidSlot,
    SourcePathNotConfigured,
    UnknownPm,
    set_locker_slot,
)
from tests.api.helpers import catalog_workbook


@pytest.fixture()
def scheduled(monkeypatch):
    """Capture Location write-back scheduling instead of touching Excel."""
    calls = []
    monkeypatch.setattr(
        "smart_locker.sync.location_writeback.schedule_write_location",
        lambda: calls.append(True),
    )
    return calls


def _point_at(monkeypatch, path):
    monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))


class TestListRegisterableDevices:
    def test_requires_configured_source(self, db_session):
        with pytest.raises(SourcePathNotConfigured):
            DeviceRegistrationService.list_registerable_devices(db_session)

    def test_missing_workbook_is_catalog_unavailable(
        self, db_session, tmp_path, monkeypatch
    ):
        _point_at(monkeypatch, tmp_path / "missing.xlsx")
        with pytest.raises(CatalogUnavailable):
            DeviceRegistrationService.list_registerable_devices(db_session)

    def test_filters_registered_case_insensitively_and_sorts_by_name(
        self, db_session, tmp_path, monkeypatch
    ):
        DeviceRepository.create(
            db_session, name="Camera", device_type="cam", pm_number="PM-001", locker_slot=1
        )
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Manufacturer", "Model"],
            ["pm-001", "Camera case variant", "Fluke", "87V"],
            ["PM-B", "Zebra Scope", "Keysight", "DSOX"],
            ["PM-A", "Alpha Station", "Weller", "WX1010"],
        ])
        _point_at(monkeypatch, path)

        rows = DeviceRegistrationService.list_registerable_devices(db_session)
        assert [r["pm_number"] for r in rows] == ["PM-A", "PM-B"]
        assert rows[0] == {
            "pm_number": "PM-A",
            "name": "Alpha Station",
            "manufacturer": "Weller",
            "model": "WX1010",
        }


class TestRegisterAndCommit:
    def _workbook(self, tmp_path, monkeypatch):
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Manufacturer", "Model"],
            ["PM-XL", "Bench Scope", "Fluke", "87V"],
        ])
        _point_at(monkeypatch, path)

    def test_requires_configured_source(self, db_session, scheduled):
        with pytest.raises(SourcePathNotConfigured):
            DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 3)
        assert scheduled == []

    def test_registers_commits_and_schedules_writeback(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        self._workbook(tmp_path, monkeypatch)
        device = DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 3)

        assert device.id is not None
        assert device.pm_number == "PM-XL"
        assert device.locker_slot == 3
        assert device.status == DeviceStatus.AVAILABLE
        assert DeviceRepository.find_by_pm(db_session, "PM-XL").id == device.id
        assert scheduled == [True]

    def test_commit_happens_before_writeback_is_scheduled(
        self, db_session, tmp_path, monkeypatch
    ):
        self._workbook(tmp_path, monkeypatch)
        order = []
        monkeypatch.setattr(db_session, "commit", lambda: order.append("commit"))
        monkeypatch.setattr(
            "smart_locker.sync.location_writeback.schedule_write_location",
            lambda: order.append("schedule"),
        )
        DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 1)
        assert order == ["commit", "schedule"]

    def test_unknown_pm_does_not_schedule(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        self._workbook(tmp_path, monkeypatch)
        with pytest.raises(UnknownPm):
            DeviceRegistrationService.register_and_commit(db_session, "NOPE", 1)
        assert scheduled == []

    def test_already_registered(self, db_session, tmp_path, monkeypatch, scheduled):
        self._workbook(tmp_path, monkeypatch)
        DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 1)
        scheduled.clear()
        with pytest.raises(AlreadyRegistered):
            DeviceRegistrationService.register_and_commit(db_session, "pm-xl", 2)
        assert scheduled == []

    @pytest.mark.parametrize("slot", [0, -1, 10_000])
    def test_invalid_slot(self, db_session, tmp_path, monkeypatch, scheduled, slot):
        self._workbook(tmp_path, monkeypatch)
        with pytest.raises(InvalidSlot):
            DeviceRegistrationService.register_and_commit(db_session, "PM-XL", slot)
        assert scheduled == []

    def test_commit_failure_rolls_back_and_skips_writeback(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        self._workbook(tmp_path, monkeypatch)
        rolled_back = []

        def boom():
            raise RuntimeError("disk full")

        monkeypatch.setattr(db_session, "commit", boom)
        monkeypatch.setattr(db_session, "rollback", lambda: rolled_back.append(True))
        with pytest.raises(RuntimeError):
            DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 1)
        assert rolled_back == [True]
        assert scheduled == []


class TestDynamicSlotCeiling:
    """Slots up to the dynamic 500 ceiling work for register and move."""

    @staticmethod
    def _workbook(tmp_path, monkeypatch):
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Manufacturer", "Model"],
            ["PM-XL", "Bench Scope", "Fluke", "87V"],
        ])
        _point_at(monkeypatch, path)

    @staticmethod
    def _device(db_session):
        return DeviceRepository.create(
            db_session,
            name="Movable Scope",
            device_type="scope",
            pm_number="PM-MOVE",
            locker_slot=1,
        )

    @pytest.mark.parametrize("slot", [15, 50, 100, 500])
    def test_register_and_commit_accepts_high_slots(
        self, db_session, tmp_path, monkeypatch, scheduled, slot
    ):
        """Registering into slot 15..500 persists it and schedules write-back."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        self._workbook(tmp_path, monkeypatch)

        device = DeviceRegistrationService.register_and_commit(db_session, "PM-XL", slot)

        assert device.locker_slot == slot
        db_session.expire_all()
        assert DeviceRepository.find_by_pm(db_session, "PM-XL").locker_slot == slot
        assert scheduled == [True]

    @pytest.mark.parametrize("slot", [15, 50, 100, 500])
    def test_set_locker_slot_accepts_high_slots(self, db_session, monkeypatch, slot):
        """Moving an existing device to slot 15..500 persists the new slot."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        device = self._device(db_session)

        moved = set_locker_slot(db_session, device, slot)

        assert moved is device
        assert device.locker_slot == slot
        db_session.expire_all()
        assert DeviceRepository.find_by_pm(db_session, "PM-MOVE").locker_slot == slot

    @pytest.mark.parametrize("slot", [0, -1, 501])
    def test_set_locker_slot_rejects_out_of_range(self, db_session, monkeypatch, slot):
        """0, -1, and 501 (above the default 500 ceiling) raise InvalidSlot."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        device = self._device(db_session)

        with pytest.raises(InvalidSlot):
            set_locker_slot(db_session, device, slot)

        assert device.locker_slot == 1

    def test_raised_ceiling_allows_slot_750(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        """SMART_LOCKER_MAX_LOCKER_SLOT=1000 admits slot 750 without restart."""
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "1000")
        device = self._device(db_session)

        set_locker_slot(db_session, device, 750)
        assert device.locker_slot == 750

        self._workbook(tmp_path, monkeypatch)
        registered = DeviceRegistrationService.register_and_commit(db_session, "PM-XL", 750)
        assert registered.locker_slot == 750
        assert scheduled == [True]


class TestDeleteRegisteredDevice:
    """DeviceRegistrationService.delete_registered_device (Plan 08)."""

    @staticmethod
    def _make_device(db_session, **overrides):
        fields = {
            "name": "Deletable Scope",
            "device_type": "scope",
            "pm_number": "PM-DEL",
            "locker_slot": 4,
        }
        fields.update(overrides)
        return DeviceRepository.create(db_session, **fields)

    @staticmethod
    def _make_borrower(db_session):
        return UserRepository.create(
            db_session,
            display_name="Borrower",
            uid_hmac="hmac-borrower",
            encrypted_card_uid="encrypted-borrower",
        )

    def test_deletes_row_frees_slot_and_tag_and_keeps_history_snapshots(
        self, db_session
    ):
        """Deletion removes the row, frees slot + tag for immediate reuse,
        and preserves borrow/return history via device snapshots."""
        device = self._make_device(db_session)
        DeviceRepository.bind_tag(db_session, device, "tag-hmac-del")
        user = self._make_borrower(db_session)
        DeviceRepository.borrow(db_session, device, user.id)
        TransactionRepository.log_borrow(db_session, user.id, device.id)
        DeviceRepository.return_device(db_session, device)
        TransactionRepository.log_return(db_session, user.id, device.id)

        deleted = DeviceRegistrationService.delete_registered_device(
            db_session, device.id
        )

        assert deleted == {
            "id": device.id,
            "pm_number": "PM-DEL",
            "name": "Deletable Scope",
            "locker_slot": 4,
        }

        # The row is completely gone from SQLite devices.
        db_session.expire_all()
        assert db_session.get(Device, device.id) is None
        assert DeviceRepository.find_by_pm(db_session, "PM-DEL") is None
        count = db_session.connection().exec_driver_sql(
            "SELECT COUNT(*) FROM devices"
        ).scalar()
        assert count == 0

        # Another device can immediately reuse the freed slot and NFC tag.
        replacement = DeviceRepository.create(
            db_session,
            name="Replacement Meter",
            device_type="meter",
            pm_number="PM-NEW",
            locker_slot=4,
        )
        DeviceRepository.bind_tag(db_session, replacement, "tag-hmac-del")
        db_session.flush()
        assert replacement.locker_slot == 4
        assert replacement.tag_hmac == "tag-hmac-del"

        # History survives detached from the device with snapshots.
        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.device_id) for t in logs] == [
            (TransactionType.BORROW, None),
            (TransactionType.RETURN, None),
        ]
        for log in logs:
            assert log.device_id is None
            assert log.device_pm_snapshot == "PM-DEL"
            assert log.device_name_snapshot == "Deletable Scope"

    def test_deleting_borrowed_device_logs_synthetic_return_and_frees_borrow(
        self, db_session, tmp_path, monkeypatch
    ):
        """A BORROWED unit logs a synthetic return with the borrower's name and
        performed_by_id, frees the loan count, and preserves the borrower's
        display name in the Excel Location cell."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-DEL", "Deletable Scope", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))

        device = self._make_device(db_session)
        user = self._make_borrower(db_session)
        admin = UserRepository.create(
            db_session,
            display_name="Admin",
            uid_hmac="hmac-admin",
            encrypted_card_uid="encrypted-admin",
            role="admin",
        )
        DeviceRepository.borrow(db_session, device, user.id)
        TransactionRepository.log_borrow(db_session, user.id, device.id)
        assert DeviceRepository.count_borrowed_by_users(db_session) == {user.id: 1}

        DeviceRegistrationService.delete_registered_device(
            db_session, device.id, performed_by_id=admin.id
        )

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.notes) for t in logs] == [
            (TransactionType.BORROW, None),
            (
                TransactionType.RETURN,
                "removed from locker database while borrowed by Borrower",
            ),
        ]
        synthetic = logs[1]
        assert synthetic.user_id == user.id
        assert synthetic.performed_by_id == admin.id
        assert synthetic.device_id is None
        assert synthetic.device_pm_snapshot == "PM-DEL"
        assert synthetic.device_name_snapshot == "Deletable Scope"

        # The borrower's loan is freed in SQLite while Excel keeps the holder.
        assert DeviceRepository.count_borrowed_by_users(db_session).get(user.id, 0) == 0
        db_session.expire_all()
        assert DeviceRepository.get_borrowed_by_user(db_session, user.id) == []
        ws = load_workbook(path).active
        assert ws.cell(row=2, column=3).value == "Borrower"

    def test_delete_cancels_armed_pending_tag_bind_for_that_device(
        self, db_session, monkeypatch
    ):
        """An armed sticker-bind window aimed at the deleted device is cancelled
        and broadcasts a tag_bind_failed SSE event."""
        device = self._make_device(db_session)
        events = []
        stub = SimpleNamespace(
            pending_tag_bind=PendingTagBind(device_id=device.id),
            broadcast_sse=lambda payload: events.append(dict(payload)),
        )
        monkeypatch.setattr(ctx_module, "context", stub)

        DeviceRegistrationService.delete_registered_device(db_session, device.id)

        assert stub.pending_tag_bind is None
        assert events == [
            {
                "event": "tag_bind_failed",
                "reason": "Device was deleted.",
            }
        ]

    def test_delete_leaves_pending_bind_armed_for_a_different_device(
        self, db_session, monkeypatch
    ):
        """A bind window aimed at another device survives the deletion."""
        device = self._make_device(db_session)
        other = self._make_device(db_session, pm_number="PM-OTHER", locker_slot=5)
        stub = SimpleNamespace(pending_tag_bind=PendingTagBind(device_id=other.id))
        monkeypatch.setattr(ctx_module, "context", stub)

        DeviceRegistrationService.delete_registered_device(db_session, device.id)

        assert stub.pending_tag_bind is not None
        assert stub.pending_tag_bind.device_id == other.id

    @pytest.mark.parametrize("initial_location", ["Locker", "Borrower"])
    def test_clears_excel_location_cell_when_workbook_reachable(
        self, db_session, tmp_path, monkeypatch, initial_location
    ):
        """The deleted device's Location cell ('Locker' or borrower name)
        is cleared to '' in the catalog workbook immediately."""
        from smart_locker.sync import location_writeback as wb_module

        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-DEL", "Deletable Scope", initial_location],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        device = self._make_device(db_session)

        DeviceRegistrationService.delete_registered_device(db_session, device.id)

        ws = load_workbook(path).active
        assert (ws.cell(row=2, column=3).value or "") == ""
        # A successful immediate clear does not leave the PM queued.
        assert pm_match_key("PM-DEL") not in wb_module._pending_cleared_pms

    def test_locked_workbook_never_blocks_deletion_and_queues_retry(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        """A missing/locked workbook cannot fail the SQLite deletion; the
        cleared Location is persisted to disk and applied after a restart."""
        from smart_locker.sync import location_writeback as wb_module

        missing_path = tmp_path / "missing.xlsx"
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(missing_path)
        )
        with wb_module._scheduled_lock:
            wb_module._pending_cleared_pms.clear()
        device = self._make_device(db_session)

        DeviceRegistrationService.delete_registered_device(db_session, device.id)

        # SQLite deletion committed despite the unreachable workbook.
        db_session.expire_all()
        assert db_session.get(Device, device.id) is None
        assert DeviceRepository.find_by_pm(db_session, "PM-DEL") is None
        # The PM stays queued in memory and on disk, and a write-back was scheduled.
        assert pm_match_key("PM-DEL") in wb_module._pending_cleared_pms
        assert wb_module._pending_cleared_persist_path().exists()
        assert scheduled == [True]

        # Simulate a kiosk service restart while the share was down, then
        # bring the workbook online and run write_location.
        wb_module._pending_cleared_pms.reset_memory()
        assert len(wb_module._pending_cleared_pms) == 0

        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-DEL", "Deletable Scope", "Locker"],
        ])
        wb_module.write_location(db_session, path)

        ws = load_workbook(path).active
        assert (ws.cell(row=2, column=3).value or "") == ""
        assert pm_match_key("PM-DEL") not in wb_module._pending_cleared_pms
        assert not wb_module._pending_cleared_persist_path().exists()

    def test_raises_device_not_found_for_unknown_id(self, db_session):
        """Deleting a device id that does not exist raises DeviceNotFound."""
        with pytest.raises(DeviceNotFound):
            DeviceRegistrationService.delete_registered_device(db_session, 99999)

    def test_set_owner_on_non_locker_pm_discards_queued_pending_clear(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        """Direct owner write on a non-locker PM drops any stale _pending_cleared_pms entry."""
        from smart_locker.services.owner_edit import set_owner
        from smart_locker.sync import location_writeback as wb_module

        missing_path = tmp_path / "missing.xlsx"
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(missing_path)
        )
        with wb_module._scheduled_lock:
            wb_module._pending_cleared_pms.clear()
        device = self._make_device(db_session)

        DeviceRegistrationService.delete_registered_device(db_session, device.id)
        assert pm_match_key("PM-DEL") in wb_module._pending_cleared_pms

        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-DEL", "Deletable Scope", "Locker"],
        ])
        res = set_owner(db_session, path, "PM-DEL", "Field Engineer")
        assert res.locker is False
        assert res.owner == "Field Engineer"
        assert pm_match_key("PM-DEL") not in wb_module._pending_cleared_pms

        # Running write_location afterward preserves 'Field Engineer'.
        wb_module.write_location(db_session, path)
        ws = load_workbook(path).active
        assert ws.cell(row=2, column=3).value == "Field Engineer"

    def test_write_location_value_discards_pending_clear_under_writer_lock(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        """write_location_value drops a queued deleted-device clear on success
        while still holding _excel_writer_lock, so a scheduled write-back that
        was waiting on the lock cannot replay the stale borrower name over
        the owner just set."""
        from smart_locker.sync import location_writeback as wb_module

        missing_path = tmp_path / "missing.xlsx"
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(missing_path)
        )
        with wb_module._scheduled_lock:
            wb_module._pending_cleared_pms.clear()
        device = self._make_device(db_session)
        borrower = UserRepository.create(
            db_session,
            display_name="Offsite Borrower",
            uid_hmac="hmac-offsite",
            encrypted_card_uid="enc-offsite",
            role="user",
        )
        DeviceRepository.borrow(db_session, device, borrower.id)
        db_session.commit()

        # Deleted while borrowed with the share down: the queued clear targets
        # the borrower's name.
        DeviceRegistrationService.delete_registered_device(db_session, device.id)
        assert scheduled == [True]
        assert (
            wb_module._pending_cleared_pms[pm_match_key("PM-DEL")]
            == "Offsite Borrower"
        )

        # Share back online; a direct write sets the new owner.
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-DEL", "Deletable Scope", "Locker"],
        ])
        res = wb_module.write_location_value(path, "PM-DEL", "Field Engineer")
        assert res.error is None
        # The stale queued clear is already gone — no discard_pending_cleared_pm
        # call needed because the discard happened under the writer lock.
        assert pm_match_key("PM-DEL") not in wb_module._pending_cleared_pms

        # A scheduled write-back running afterwards cannot overwrite the owner.
        wb_module.write_location(db_session, path)
        ws = load_workbook(path).active
        assert ws.cell(row=2, column=3).value == "Field Engineer"

    def test_write_location_value_keeps_pending_clear_when_pm_not_in_workbook(
        self, db_session, tmp_path, monkeypatch, scheduled
    ):
        """A skipped direct write (PM row absent) keeps the queued clear so a
        later retry still applies the deleted device's holder."""
        from smart_locker.sync import location_writeback as wb_module

        missing_path = tmp_path / "missing.xlsx"
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(missing_path)
        )
        with wb_module._scheduled_lock:
            wb_module._pending_cleared_pms.clear()
        device = self._make_device(db_session)
        DeviceRegistrationService.delete_registered_device(db_session, device.id)
        assert pm_match_key("PM-DEL") in wb_module._pending_cleared_pms

        # A workbook that does not carry the PM row: the direct write skips.
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-OTHER", "Other Scope", "Locker"],
        ])
        res = wb_module.write_location_value(path, "PM-DEL", "Field Engineer")
        assert res.error is None
        assert res.skipped == 1
        assert res.written == 0
        assert res.unchanged == 0
        # Skipped writes keep the queued clear queued.
        assert pm_match_key("PM-DEL") in wb_module._pending_cleared_pms
