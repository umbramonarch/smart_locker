"""
File: test_calibration.py
Description: Calibration warnings through the real routes: a due-soon badge
             before the due date, and prominent calibration warnings (without
             blocking borrow or transfer) on the due date and after, while
             return stays open. Payload fields ride GET /api/devices and the
             public dashboard feeds.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_calibration.py -v
"""
from datetime import date, timedelta

import pytest

from config.settings import max_borrows
from smart_locker.database.models import DeviceStatus, TransactionType
from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
)

TODAY = date(2026, 10, 15)


@pytest.fixture(autouse=True)
def _freeze_today(monkeypatch):
    """Pin the calibration service's reference date so the suite is stable."""
    monkeypatch.setattr(
        "smart_locker.services.calibration._today", lambda: TODAY
    )


def _mk_device(db_session, *, pm, slot, cal=None, name=None, tagged=True):
    """One cabinet unit (slot assigned) with an optional calibration date."""
    d = DeviceRepository.create(
        db_session,
        name=name or f"Meter {pm}",
        device_type="Tool",
        pm_number=pm,
        locker_slot=slot,
        calibration_due=cal,
    )
    if tagged:
        # The kiosk borrow/return feed lists only units with a bound sticker.
        DeviceRepository.bind_tag(db_session, d, f"cal-tag-{pm}")
    return d


class TestCalibrationBorrowBlock:
    """POST /api/devices/{id}/borrow — due and overdue units borrow with a warning."""

    def test_borrow_day_before_due_succeeds(
        self, client, mock_context, test_user, db_session
    ):
        """The day before the due date borrows with a due-soon note, no block."""
        cal = TODAY + timedelta(days=1)
        device = _mk_device(
            db_session, pm="PM-101", slot=11, cal=cal
        )
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["message"] == f"{device.name} borrowed."
        assert data["calibration_state"] == "due_soon"
        assert (
            data["calibration_warning"]
            == f"Note: Calibration is due in 1 day(s) ({cal.isoformat()})."
        )

        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id
        txns = TransactionRepository.get_device_history(db_session, device.id)
        assert [t.transaction_type for t in txns] == [TransactionType.BORROW]

    def test_borrow_on_due_date_succeeds_with_warning(
        self, client, mock_context, test_user, db_session
    ):
        """Due today borrows with a calibration warning and audit note."""
        device = _mk_device(db_session, pm="PM-102", slot=12, cal=TODAY)
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.status_code == 200
        data = resp.json()
        expected_warning = f"Warning: Calibration is due today ({TODAY.isoformat()})."
        assert data["success"] is True
        assert data["message"] == f"{device.name} borrowed."
        assert data["calibration_state"] == "due"
        assert data["calibration_warning"] == expected_warning

        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id
        txns = TransactionRepository.get_device_history(db_session, device.id)
        assert [t.transaction_type for t in txns] == [TransactionType.BORROW]
        assert txns[0].notes == expected_warning

    def test_borrow_overdue_succeeds_with_warning(
        self, client, mock_context, test_user, db_session
    ):
        """Overdue borrows with a calibration warning naming the missed date."""
        due = TODAY - timedelta(days=3)
        device = _mk_device(db_session, pm="PM-103", slot=13, cal=due)
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.status_code == 200
        data = resp.json()
        expected_warning = (
            f"Warning: Calibration is overdue by 3 day(s) (due {due.isoformat()})."
        )
        assert data["success"] is True
        assert data["message"] == f"{device.name} borrowed."
        assert data["calibration_state"] == "overdue"
        assert data["calibration_warning"] == expected_warning

        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id
        txns = TransactionRepository.get_device_history(db_session, device.id)
        assert [t.transaction_type for t in txns] == [TransactionType.BORROW]
        assert txns[0].notes == expected_warning

    def test_borrow_without_calibration_succeeds(
        self, client, mock_context, test_user, db_session
    ):
        """No calibration date is never blocked and carries no warning."""
        device = _mk_device(db_session, pm="PM-104", slot=14, cal=None)
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["calibration_state"] is None
        assert data["calibration_warning"] is None

    def test_return_overdue_succeeds(
        self, client, mock_context, test_user, db_session
    ):
        """Borrow and subsequent return of an overdue unit both succeed."""
        device = _mk_device(
            db_session, pm="PM-105", slot=15, cal=TODAY - timedelta(days=10)
        )
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        resp = client.post(f"/api/devices/{device.id}/return")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.AVAILABLE
        assert device.current_borrower_id is None

    def test_transfer_overdue_succeeds(
        self, client, mock_context, test_user, admin_user, db_session
    ):
        """Handover of an overdue unit succeeds and records transfer audit logs."""
        due = TODAY - timedelta(days=1)
        device = _mk_device(
            db_session, pm="PM-106", slot=16, cal=due
        )
        DeviceRepository.borrow(db_session, device, admin_user.id)
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/transfer")
        assert resp.status_code == 200
        data = resp.json()
        expected_warning = (
            f"Warning: Calibration is overdue by 1 day(s) (due {due.isoformat()})."
        )
        assert data["success"] is True
        assert data["message"] == f"{device.name} transferred to you."
        assert data["calibration_state"] == "overdue"
        assert data["calibration_warning"] == expected_warning

        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id
        txns = TransactionRepository.get_device_history(db_session, device.id)
        assert len(txns) == 2
        by_type = {t.transaction_type: t for t in txns}
        assert set(by_type) == {
            TransactionType.RETURN,
            TransactionType.BORROW,
        }
        assert (
            by_type[TransactionType.BORROW].notes
            == f"transferred from {admin_user.display_name}; {expected_warning}"
        )


class TestCalibrationPayload:
    """calibration_state / calibration_days_left on the device feeds."""

    def test_devices_payload_states(
        self, client, mock_context, test_user, db_session
    ):
        """GET /api/devices carries the state the kiosk badge renders."""
        ok = _mk_device(
            db_session, pm="PM-201", slot=21,
            cal=TODAY + timedelta(days=60), name="FarAway",
        )
        soon = _mk_device(
            db_session, pm="PM-202", slot=22,
            cal=TODAY + timedelta(days=5), name="DueSoon",
        )
        due = _mk_device(db_session, pm="PM-203", slot=23, cal=TODAY, name="DueToday")
        over = _mk_device(
            db_session, pm="PM-204", slot=24,
            cal=TODAY - timedelta(days=2), name="Overdue",
        )
        none = _mk_device(db_session, pm="PM-205", slot=25, cal=None, name="NoDate")
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.get("/api/devices")
        assert resp.status_code == 200
        by_pm = {d["pm_number"]: d for d in resp.json()}

        soon_due = (TODAY + timedelta(days=5)).isoformat()
        over_due = (TODAY - timedelta(days=2)).isoformat()
        assert by_pm[ok.pm_number]["calibration_state"] == "ok"
        assert by_pm[ok.pm_number]["calibration_days_left"] == 60
        assert by_pm[ok.pm_number]["calibration_warning"] is None
        assert by_pm[soon.pm_number]["calibration_state"] == "due_soon"
        assert by_pm[soon.pm_number]["calibration_days_left"] == 5
        assert (
            by_pm[soon.pm_number]["calibration_warning"]
            == f"Note: Calibration is due in 5 day(s) ({soon_due})."
        )
        assert by_pm[due.pm_number]["calibration_state"] == "due"
        assert by_pm[due.pm_number]["calibration_days_left"] == 0
        assert (
            by_pm[due.pm_number]["calibration_warning"]
            == f"Warning: Calibration is due today ({TODAY.isoformat()})."
        )
        assert by_pm[over.pm_number]["calibration_state"] == "overdue"
        assert by_pm[over.pm_number]["calibration_days_left"] == -2
        assert (
            by_pm[over.pm_number]["calibration_warning"]
            == f"Warning: Calibration is overdue by 2 day(s) (due {over_due})."
        )
        assert by_pm[none.pm_number]["calibration_state"] is None
        assert by_pm[none.pm_number]["calibration_days_left"] is None
        assert by_pm[none.pm_number]["calibration_warning"] is None

    def test_dashboard_devices_payload_is_public(
        self, lan_client, db_session
    ):
        """The LAN dashboard Locker feed carries the same state, no gate."""
        device = _mk_device(
            db_session, pm="PM-206", slot=26,
            cal=TODAY + timedelta(days=3), name="BenchPsu",
        )
        db_session.commit()

        resp = lan_client.get("/api/dashboard/devices")
        assert resp.status_code == 200
        row = next(d for d in resp.json() if d["pm_number"] == "PM-206")
        assert row["calibration_state"] == "due_soon"
        assert row["calibration_days_left"] == 3

    def test_dashboard_inventory_payload_is_public(
        self, lan_client, db_session, tmp_path, monkeypatch
    ):
        """Inventory rows (catalog incl. non-locker) carry the state too."""
        from tests.api.helpers import catalog_workbook

        _mk_device(
            db_session, pm="PM-207", slot=27,
            cal=TODAY - timedelta(days=1), name="OldScope",
        )
        db_session.commit()

        path = catalog_workbook(tmp_path, [
            ["PM", "Name", "Location", "Calibration due"],
            ["PM-207", "OldScope", "Locker", (TODAY - timedelta(days=1)).isoformat()],
            ["PM-208", "Shelf Tool", "Workshop", (TODAY + timedelta(days=2)).isoformat()],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))

        resp = lan_client.get("/api/dashboard/inventory")
        assert resp.status_code == 200
        by_pm = {d["pm_number"]: d for d in resp.json()}
        assert by_pm["PM-207"]["calibration_state"] == "overdue"
        assert by_pm["PM-208"]["calibration_state"] == "due_soon"

    def test_warn_window_env_controls_badge(
        self, client, mock_context, test_user, db_session, monkeypatch
    ):
        """SMART_LOCKER_CALIBRATION_WARN_DAYS moves the due-soon boundary."""
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "2")
        device = _mk_device(
            db_session, pm="PM-209", slot=29,
            cal=TODAY + timedelta(days=5), name="WarnEdge",
        )
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.get("/api/devices")
        row = next(d for d in resp.json() if d["pm_number"] == "PM-209")
        # 5 days out is beyond a 2-day window — no badge, borrow allowed.
        assert row["calibration_state"] == "ok"
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.json()["success"] is True

    def test_config_exposes_warn_days(self, client):
        """/api/config hands the kiosk the warn window for its fallback."""
        resp = client.get("/api/config")
        assert resp.status_code == 200
        assert resp.json()["calibration_warn_days"] == 14

    def test_borrow_limit_reason_names_the_limit(
        self, client, mock_context, test_user, db_session
    ):
        """While reasons exist, the limit refusal says why too."""
        limit = max_borrows()
        for i in range(limit):
            d = _mk_device(
                db_session, pm=f"PM-3{i:02d}", slot=30 + i, name=f"Held {i}"
            )
            DeviceRepository.borrow(db_session, d, test_user.id)
        device = _mk_device(db_session, pm="PM-399", slot=30 + limit, name="OneTooMany")
        db_session.commit()

        mock_context.session_mgr.start_session(test_user)
        resp = client.post(f"/api/devices/{device.id}/borrow")
        assert resp.json() == {
            "success": False,
            "message": (
                f"Could not borrow OneTooMany: "
                f"borrow limit reached ({limit}/{limit})."
            ),
        }

    def test_warn_window_boundary_14_15(
        self, client, mock_context, test_user, db_session
    ):
        """Default window: due in 14 days warns, 15 days is plain ok."""
        edge = _mk_device(
            db_session, pm="PM-310", slot=40,
            cal=TODAY + timedelta(days=14), name="WarnEdge14",
        )
        past = _mk_device(
            db_session, pm="PM-311", slot=41,
            cal=TODAY + timedelta(days=15), name="WarnEdge15",
        )
        db_session.commit()
        mock_context.session_mgr.start_session(test_user)
        by_pm = {d["pm_number"]: d for d in client.get("/api/devices").json()}
        assert by_pm[edge.pm_number]["calibration_state"] == "due_soon"
        assert by_pm[past.pm_number]["calibration_state"] == "ok"

    def test_warn_env_invalid_and_negative_fall_back(
        self, monkeypatch
    ):
        """A non-integer warn env falls back to 14; negatives clamp to 0."""
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "banana")
        from config.settings import calibration_warn_days
        assert calibration_warn_days() == 14
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "-3")
        assert calibration_warn_days() == 0

    def test_transfer_due_today_succeeds(
        self, client, mock_context, test_user, admin_user, db_session
    ):
        """Handover into a due-today unit succeeds and records transfer logs."""
        device = _mk_device(db_session, pm="PM-320", slot=42, cal=TODAY)
        DeviceRepository.borrow(db_session, device, test_user.id)
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            f"/api/devices/{device.id}/transfer",
            json={"target_user_id": test_user.id},
        )
        assert resp.status_code == 200
        data = resp.json()
        expected_warning = f"Warning: Calibration is due today ({TODAY.isoformat()})."
        assert data["success"] is True
        assert data["message"] == f"{device.name} transferred to you."
        assert data["calibration_state"] == "due"
        assert data["calibration_warning"] == expected_warning
        db_session.expire_all()
        device = DeviceRepository.find_by_id(db_session, device.id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == admin_user.id
        txns = TransactionRepository.get_device_history(db_session, device.id)
        assert len(txns) == 2
        by_type = {t.transaction_type: t for t in txns}
        assert set(by_type) == {
            TransactionType.RETURN,
            TransactionType.BORROW,
        }
        assert (
            by_type[TransactionType.BORROW].notes
            == f"transferred from {test_user.display_name}; {expected_warning}"
        )
