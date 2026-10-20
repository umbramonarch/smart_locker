"""
File: test_device_registration.py
Description: Unit tests for DeviceRegistrationService (registerable catalog
             listing and register-and-commit with Location write-back).
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_device_registration.py -v
"""

import pytest

from smart_locker.database.models import DeviceStatus
from smart_locker.database.repositories import DeviceRepository
from smart_locker.services.device_registration import (
    AlreadyRegistered,
    CatalogUnavailable,
    DeviceRegistrationService,
    InvalidSlot,
    SourcePathNotConfigured,
    UnknownPm,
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
