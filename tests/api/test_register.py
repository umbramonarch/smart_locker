"""
File: test_register.py
Description: Tests for self-registration (approved-name gate plus the Plan 06
             cardless "Pending Card" claim path), admin register, Register
             Device, the Kiosk Admin owner endpoint on locker devices,
             loopback gating of POST /api/register and /cancel, and the
             Kiosk Admin permanent device deletion endpoint (Plan 08).
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_register.py -v
"""
import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from smart_locker.api.app_context import PendingRegistration, PendingTagBind
from smart_locker.api.routes import router
from smart_locker.auth.session_manager import SessionManager
from smart_locker.database.models import (
    DeviceStatus,
    TransactionLog,
    TransactionType,
    UserRole,
)
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    UserRepository,
)
from smart_locker.security.hashing import compute_uid_hmac

import smart_locker.api.app_context as ctx_module
from tests.api.helpers import catalog_workbook

class TestRegistrantEndpoints:
    """Tests for the registrant list and registration validation API endpoints."""

    def test_get_registrants_empty(self, client):
        """GET /api/registrants returns empty list when no registrants exist."""
        resp = client.get("/api/registrants")
        assert resp.status_code == 200
        assert resp.json()["names"] == []

    def test_get_registrants_returns_names(self, client, db_session):
        """GET /api/registrants returns names from the registrants table."""
        RegistrantRepository.add_names(db_session, {"Alice", "Bob"})
        db_session.commit()

        resp = client.get("/api/registrants")
        assert resp.status_code == 200
        names = resp.json()["names"]
        assert "Alice" in names
        assert "Bob" in names

    def test_get_registrants_excludes_registered_users(self, client, db_session):
        """GET /api/registrants excludes names that already have a User record."""
        RegistrantRepository.add_names(db_session, {"Alice", "Bob"})
        # "Alice" is already registered as a user
        UserRepository.create(
            db_session,
            display_name="Alice",
            uid_hmac="mmhash" * 10 + "mmmm",
            encrypted_card_uid="encrypted_mm",
        )
        db_session.commit()

        resp = client.get("/api/registrants")
        names = resp.json()["names"]
        # Alice should be excluded, Bob should remain
        assert "Alice" not in names
        assert "Bob" in names

    def test_register_validates_against_registrants(self, client, db_session, mock_context):
        """POST /api/register rejects names not in the registrants list."""
        # No registrants exist — any name should be rejected
        mock_context.pending_registration = None
        resp = client.post("/api/register", json={"name": "Unknown Person"})
        assert resp.status_code == 403
        assert "approved list" in resp.json()["detail"].lower()

    def test_register_accepts_approved_name(self, client, db_session, mock_context):
        """POST /api/register accepts a name that exists in the registrants list."""
        RegistrantRepository.add_names(db_session, {"Alice"})
        db_session.commit()
        mock_context.pending_registration = None

        resp = client.post("/api/register", json={"name": "Alice"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_register_allows_cardless_user_to_claim_row(
        self, client, db_session, mock_context
    ):
        """A cardless "Pending Card" user may self-register even if not a registrant.

        Plan 06: an admin owner edit created the row without a card. The person
        appears on the kiosk register list and may start registration; the
        armed window claims the existing row's canonical name spelling.
        """
        UserRepository.create(
            db_session,
            display_name="Vacation Colleague",
            uid_hmac=None,
            encrypted_card_uid=None,
        )
        db_session.commit()
        mock_context.pending_registration = None

        # The pending-card name is offered on the kiosk register screen.
        names = client.get("/api/registrants").json()["names"]
        assert "Vacation Colleague" in names

        resp = client.post("/api/register", json={"name": "vacation colleague"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        pending = mock_context.pending_registration
        assert pending is not None
        assert pending.display_name == "Vacation Colleague"

    def test_register_rejects_name_whose_user_already_has_a_card(
        self, client, db_session, mock_context
    ):
        """A name whose user row already carries a card is 409, approved or not."""
        RegistrantRepository.add_names(db_session, {"Alice"})
        UserRepository.create(
            db_session,
            display_name="Alice",
            uid_hmac="already-bound-hmac",
            encrypted_card_uid="encrypted_abc",
        )
        db_session.commit()
        mock_context.pending_registration = None

        resp = client.post("/api/register", json={"name": "Alice"})

        assert resp.status_code == 409
        assert "already registered" in resp.json()["detail"].lower()
        assert mock_context.pending_registration is None

    def test_register_rejects_inactive_cardless_user(
        self, client, db_session, mock_context
    ):
        """A soft-removed cardless user cannot self-register at the kiosk."""
        RegistrantRepository.add_names(db_session, {"Removed Colleague"})
        inactive = UserRepository.create(
            db_session,
            display_name="Removed Colleague",
            uid_hmac=None,
            encrypted_card_uid=None,
        )
        inactive.is_active = False
        db_session.commit()
        mock_context.pending_registration = None

        resp = client.post("/api/register", json={"name": "Removed Colleague"})

        assert resp.status_code == 403
        assert mock_context.pending_registration is None

    def test_admin_register_accepts_any_name(
        self, client, db_session, mock_context, admin_user
    ):
        """POST /api/admin/register accepts any name without registrant validation."""
        mock_context.session_mgr.start_session(admin_user)
        mock_context.pending_registration = None
        mock_context.pending_tag_bind = None

        resp = client.post("/api/admin/register", json={"name": "Not In List"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        assert mock_context.pending_registration is not None

    def test_admin_register_rejects_armed_bind(
        self, client, db_session, mock_context, admin_user
    ):
        """Admin register does not drop a non-expired device-tag bind window."""
        mock_context.session_mgr.start_session(admin_user)
        mock_context.pending_registration = None
        mock_context.pending_tag_bind = PendingTagBind(device_id=1)

        resp = client.post("/api/admin/register", json={"name": "Not In List"})
        assert resp.status_code == 409
        assert mock_context.pending_tag_bind is not None
        assert mock_context.pending_tag_bind.device_id == 1
        assert mock_context.pending_registration is None

    def test_admin_register_rejects_non_admin(
        self, client, db_session, mock_context, test_user
    ):
        """POST /api/admin/register rejects non-admin users."""
        mock_context.session_mgr.start_session(test_user)

        resp = client.post("/api/admin/register", json={"name": "Someone"})
        assert resp.status_code == 403

    def test_admin_register_requires_session(self, client, mock_context):
        """POST /api/admin/register requires an active session."""
        resp = client.post("/api/admin/register", json={"name": "Someone"})
        assert resp.status_code == 401

    def test_lan_cannot_start_registration(self, lan_client, db_session, mock_context):
        """LAN POST /api/register must not arm enrollment or clear a kiosk bind."""
        RegistrantRepository.add_names(db_session, {"Alice"})
        db_session.commit()
        mock_context.pending_registration = None
        mock_context.pending_tag_bind = PendingTagBind(device_id=7)
        resp = lan_client.post("/api/register", json={"name": "Alice"})
        assert resp.status_code == 403
        assert mock_context.pending_registration is None
        assert mock_context.pending_tag_bind is not None
        assert mock_context.pending_tag_bind.device_id == 7

    def test_lan_cannot_cancel_registration(self, lan_client, mock_context):
        """LAN cancel must not drop kiosk registration or a dashboard-armed bind."""
        mock_context.pending_registration = PendingRegistration(display_name="Alice")
        mock_context.pending_tag_bind = PendingTagBind(
            device_id=1, from_dashboard=True
        )
        resp = lan_client.post("/api/register/cancel")
        assert resp.status_code == 403
        assert mock_context.pending_registration is not None
        assert mock_context.pending_tag_bind is not None
        assert mock_context.pending_tag_bind.from_dashboard is True


class TestRegisterDeviceApi:
    """Admin POST /api/admin/devices/register creates a locker row from Excel."""

    def test_registerable_requires_session(self, client, mock_context):
        resp = client.get("/api/admin/devices/registerable")
        assert resp.status_code == 401

    def test_registerable_rejects_non_admin(
        self, client, mock_context, test_user
    ):
        mock_context.session_mgr.start_session(test_user)
        resp = client.get("/api/admin/devices/registerable")
        assert resp.status_code == 403

    def test_registerable_lists_only_unregistered_rows(
        self, client, mock_context, admin_user, test_devices, tmp_path,
        monkeypatch, db_session
    ):
        """Every Excel row with an id that is not in the locker is offered."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Manufacturer", "Model"],
            ["PM-001", "Camera", "Fluke", "87V"],   # already a locker row
            ["PM-WAIT", "Bench Scope", "Keysight", "DSOX"],
            ["WG-77", "Solder Station", "Weller", "WX1010"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.get("/api/admin/devices/registerable")
        assert resp.status_code == 200
        rows = {d["pm_number"]: d for d in resp.json()}
        assert "PM-WAIT" in rows
        assert "WG-77" in rows          # any catalog id is offered, not PM-only
        assert "PM-001" not in rows     # registered rows are never offered
        assert rows["PM-WAIT"]["name"] == "Bench Scope"

    def test_registerable_excludes_case_variant_of_registered_pm(
        self, client, mock_context, admin_user, test_devices, tmp_path,
        monkeypatch, db_session
    ):
        """The picker uses the same case-insensitive PM match as registration."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name"],
            ["pm-001", "Camera case variant"],
            ["PM-WAIT", "Bench Scope"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        rows = client.get("/api/admin/devices/registerable").json()
        assert {row["pm_number"] for row in rows} == {"PM-WAIT"}

    def test_registerable_share_down_is_503(
        self, client, mock_context, admin_user, tmp_path, monkeypatch
    ):
        """A missing workbook is 503, not an empty list."""
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(tmp_path / "missing.xlsx")
        )
        mock_context.session_mgr.start_session(admin_user)
        resp = client.get("/api/admin/devices/registerable")
        assert resp.status_code == 503

    def test_register_requires_session(self, client, mock_context):
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-001", "locker_slot": 1},
        )
        assert resp.status_code == 401

    def test_register_rejects_non_admin(self, client, mock_context, test_user):
        mock_context.session_mgr.start_session(test_user)
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-001", "locker_slot": 1},
        )
        assert resp.status_code == 403

    def test_register_accepts_admin(
        self, client, mock_context, admin_user, db_session, tmp_path, monkeypatch
    ):
        """Known PM + free slot inserts the locker row and arms the sticker bind."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer", "Model"],
            ["PM-XL", "Fluke", "87V"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        mock_context.session_mgr.start_session(admin_user)
        mock_context.pending_tag_bind = None
        scheduled = []
        monkeypatch.setattr(
            "smart_locker.sync.location_writeback.schedule_write_location",
            lambda: scheduled.append(True),
        )
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-XL", "locker_slot": 7},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["pm_number"] == "PM-XL"
        assert body["locker_slot"] == 7
        device = DeviceRepository.find_by_pm(db_session, "PM-XL")
        assert device is not None
        assert device.locker_slot == 7
        assert mock_context.pending_tag_bind.device_id == device.id
        assert scheduled == [True]

    def test_register_unknown_pm(
        self, client, mock_context, admin_user, db_session, tmp_path, monkeypatch
    ):
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer"],
            ["PM-001", "Fluke"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-MISSING", "locker_slot": 1},
        )
        assert resp.status_code == 404
        assert DeviceRepository.find_by_pm(db_session, "PM-MISSING") is None

    def test_register_shared_slot(
        self, client, mock_context, admin_user, test_devices, tmp_path, monkeypatch,
        db_session
    ):
        """A second PM registers into an occupied slot — slots are shared."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer"],
            ["PM-NEW", "Keysight"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-NEW", "locker_slot": test_devices[0].locker_slot},
        )
        assert resp.status_code == 200
        db_session.expire_all()
        device = DeviceRepository.find_by_pm(db_session, "PM-NEW")
        assert device is not None
        assert device.locker_slot == test_devices[0].locker_slot
        assert device.status == DeviceStatus.AVAILABLE
        # The bind window points at the new row, not the existing occupant.
        assert mock_context.pending_tag_bind.device_id == device.id
        occupants = DeviceRepository.find_all_by_slot(
            db_session, test_devices[0].locker_slot
        )
        assert {d.pm_number for d in occupants} == {"PM-001", "PM-NEW"}

    def test_register_duplicate_pm_stays_409(
        self, client, mock_context, admin_user, test_devices, tmp_path, monkeypatch,
        db_session
    ):
        """Duplicate PM is still refused; sharing a slot does not loosen PMs."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer"],
            ["PM-001", "Keysight"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-001", "locker_slot": 9},
        )
        assert resp.status_code == 409
        assert len(DeviceRepository.find_all_by_slot(db_session, 9)) == 0

    def test_set_slot_accepts_admin(
        self, client, mock_context, admin_user, test_devices, db_session
    ):
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": 9},
        )
        assert resp.status_code == 200
        db_session.expire_all()
        assert test_devices[0].locker_slot == 9

    def test_set_slot_to_occupied_slot(
        self, client, mock_context, admin_user, test_devices, db_session
    ):
        """Moving onto an occupied slot is allowed — both rows keep the slot."""
        mock_context.session_mgr.start_session(admin_user)
        target_slot = test_devices[1].locker_slot
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": target_slot},
        )
        assert resp.status_code == 200
        db_session.expire_all()
        occupants = DeviceRepository.find_all_by_slot(db_session, target_slot)
        assert {d.id for d in occupants} == {test_devices[0].id, test_devices[1].id}

    def test_set_slot_requires_session(self, client, mock_context, test_devices):
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": 9},
        )
        assert resp.status_code == 401

    def test_register_slot_over_cap_is_422(
        self, client, mock_context, admin_user
    ):
        """locker_slot=999999 is rejected before insert (I22)."""
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-001", "locker_slot": 999999},
        )
        assert resp.status_code == 422

    def test_set_slot_over_cap_is_422(
        self, client, mock_context, admin_user, test_devices
    ):
        """Change-slot also enforces MAX_LOCKER_SLOT."""
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": 999999},
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize("slot", [15, 50, 100, 500])
    def test_register_and_set_slot_accept_high_slots(
        self, client, mock_context, admin_user, test_devices, db_session,
        tmp_path, monkeypatch, slot
    ):
        """Register Device and change-slot accept slots up to the 500 ceiling."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer", "Model"],
            ["PM-XL", "Fluke", "87V"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        monkeypatch.setattr(
            "smart_locker.sync.location_writeback.schedule_write_location",
            lambda: None,
        )
        mock_context.session_mgr.start_session(admin_user)
        mock_context.pending_tag_bind = None

        reg = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-XL", "locker_slot": slot},
        )
        assert reg.status_code == 200
        assert reg.json()["locker_slot"] == slot

        moved = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": slot},
        )
        assert moved.status_code == 200
        assert moved.json()["locker_slot"] == slot

        db_session.expire_all()
        assert DeviceRepository.find_by_pm(db_session, "PM-XL").locker_slot == slot
        assert test_devices[0].locker_slot == slot

    def test_register_and_set_slot_reject_501_until_ceiling_raised(
        self, client, mock_context, admin_user, test_devices, db_session,
        tmp_path, monkeypatch
    ):
        """locker_slot=501 is 422 under the default ceiling and 200 at 600."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Manufacturer"],
            ["PM-XL", "Fluke"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        monkeypatch.setattr(
            "smart_locker.sync.location_writeback.schedule_write_location",
            lambda: None,
        )
        mock_context.session_mgr.start_session(admin_user)
        mock_context.pending_tag_bind = None

        reg = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-XL", "locker_slot": 501},
        )
        assert reg.status_code == 422

        moved = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": 501},
        )
        assert moved.status_code == 422

        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "600")

        reg_again = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-XL", "locker_slot": 501},
        )
        assert reg_again.status_code == 200
        assert reg_again.json()["locker_slot"] == 501

        moved_again = client.post(
            f"/api/admin/devices/{test_devices[0].id}/slot",
            json={"locker_slot": 501},
        )
        assert moved_again.status_code == 200

        db_session.expire_all()
        assert DeviceRepository.find_by_pm(db_session, "PM-XL").locker_slot == 501
        assert test_devices[0].locker_slot == 501


class TestAdminDeviceOwnerApi:
    """Kiosk Admin POST /api/admin/devices/{device_id}/owner (Plan 06).

    SQLite-first owner editing from the kiosk admin menu: assigns a locker
    device to a registered or cardless user (logging the prior borrower's
    return as performed by the admin) and clears the borrower on request.
    """

    def test_owner_requires_session(self, client, mock_context, test_devices):
        """No kiosk session -> 401, nothing changes."""
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/owner",
            json={"owner": "Alex"},
        )
        assert resp.status_code == 401

    def test_owner_rejects_non_admin(self, client, mock_context, test_user, test_devices):
        """A plain user session -> 403, nothing changes."""
        mock_context.session_mgr.start_session(test_user)
        resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/owner",
            json={"owner": "Alex"},
        )
        assert resp.status_code == 403

    def test_owner_unknown_device_is_404(self, client, mock_context, admin_user):
        mock_context.session_mgr.start_session(admin_user)
        resp = client.post(
            "/api/admin/devices/99999/owner",
            json={"owner": "Alex"},
        )
        assert resp.status_code == 404

    def test_owner_reassigns_registered_user_and_logs_admin_return(
        self, client, mock_context, admin_user, test_user, test_devices, db_session
    ):
        """Reassignment moves the loan and attributes the prior return to the admin."""
        device = test_devices[0]
        DeviceRepository.borrow(db_session, device, test_user.id)
        second = UserRepository.create(
            db_session,
            display_name="Second User",
            uid_hmac="hmac-second",
            encrypted_card_uid="encrypted_second",
        )
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": "Second User"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "success": True,
            "device_id": device.id,
            "pm_number": "PM-001",
            "owner": "Second User",
            "locker": True,
            "status": "borrowed",
            "borrower_name": "Second User",
        }
        db_session.expire_all()
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == second.id

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.user_id, t.notes, t.performed_by_id) for t in logs] == [
            (
                TransactionType.RETURN,
                test_user.id,
                "owner changed via admin",
                admin_user.id,
            ),
            (
                TransactionType.BORROW,
                second.id,
                "assigned via admin",
                admin_user.id,
            ),
        ]

    def test_owner_assigns_cardless_user_for_unknown_name(
        self, client, mock_context, admin_user, test_devices, db_session
    ):
        """An unknown name creates a cardless "Pending Card" row holding the loan."""
        device = test_devices[0]
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": "Vacation Colleague"},
        )

        assert resp.status_code == 200
        db_session.expire_all()
        cardless = UserRepository.find_by_display_name(
            db_session, "Vacation Colleague"
        )
        assert cardless is not None
        assert cardless.uid_hmac is None
        assert cardless.encrypted_card_uid is None
        assert cardless.is_active is True
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == cardless.id

    def test_owner_reactivates_deactivated_user(
        self, client, mock_context, admin_user, test_devices, db_session
    ):
        """A soft-removed cardless user is reactivated rather than duplicated."""
        device = test_devices[0]
        retired = UserRepository.create(
            db_session,
            display_name="Retired Cardless User",
            uid_hmac=None,
            encrypted_card_uid=None,
        )
        retired.is_active = False
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": "Retired Cardless User"},
        )

        assert resp.status_code == 200
        db_session.expire_all()
        assert device.current_borrower_id == retired.id
        assert retired.is_active is True
        assert retired.uid_hmac is None
        assert len(UserRepository.list_all(db_session)) == 2  # admin + retired

    def test_owner_refuses_deactivated_user_with_card(
        self, client, mock_context, admin_user, test_devices, db_session
    ):
        """An inactive user who still has a bound card stays inactive (400)."""
        device = test_devices[0]
        retired = UserRepository.create(
            db_session,
            display_name="Removed Carded User",
            uid_hmac="hmac-retired",
            encrypted_card_uid="encrypted_retired",
        )
        retired.is_active = False
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": "Removed Carded User"},
        )

        assert resp.status_code == 400
        assert "removed" in resp.json()["detail"].lower()
        db_session.expire_all()
        assert retired.is_active is False
        assert device.status == DeviceStatus.AVAILABLE
        assert device.current_borrower_id is None

    def test_owner_refreshes_device_under_lock_and_logs_calibration_warning(
        self,
        client,
        mock_context,
        admin_user,
        test_user,
        test_devices,
        db_session,
        monkeypatch,
    ):
        """Device state is re-read inside USER_STATE_LOCK, and overdue cal warns."""
        from datetime import date, timedelta
        from smart_locker.services import owner_edit as owner_edit_mod

        device = test_devices[0]
        device.calibration_due = date.today() - timedelta(days=5)
        second = UserRepository.create(
            db_session,
            display_name="Second User",
            uid_hmac="hmac-second",
            encrypted_card_uid="encrypted_second",
        )
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        orig_find_by_pm = DeviceRepository.find_by_pm

        def _find_by_pm_then_concurrent_borrow(session, pm):
            loaded = orig_find_by_pm(session, pm)
            if loaded is not None:
                # Simulate a kiosk borrow committing after find_by_pm read
                # device as AVAILABLE, before _apply_locker_owner_sqlite
                # enters USER_STATE_LOCK.
                session.connection().exec_driver_sql(
                    "UPDATE devices SET status = 'BORROWED', current_borrower_id = :uid "
                    "WHERE id = :did",
                    {"uid": test_user.id, "did": loaded.id},
                )
            return loaded

        monkeypatch.setattr(
            owner_edit_mod.DeviceRepository,
            "find_by_pm",
            _find_by_pm_then_concurrent_borrow,
        )

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": "Second User"},
        )

        assert resp.status_code == 200
        db_session.expire_all()
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == second.id

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert len(logs) == 2
        assert logs[0].transaction_type == TransactionType.RETURN
        assert logs[0].user_id == test_user.id
        assert logs[0].notes == "owner changed via admin"
        assert logs[0].performed_by_id == admin_user.id
        assert logs[1].transaction_type == TransactionType.BORROW
        assert logs[1].user_id == second.id
        assert logs[1].performed_by_id == admin_user.id
        assert "assigned via admin;" in (logs[1].notes or "")
        assert "overdue" in (logs[1].notes or "").lower()

    @pytest.mark.parametrize("clear", ["", "Available", "Locker"])
    def test_owner_clear_returns_device_to_locker(
        self, client, mock_context, admin_user, test_user, test_devices, db_session,
        clear
    ):
        """Blank or locker-token owner returns the device and logs the admin return."""
        device = test_devices[0]
        DeviceRepository.borrow(db_session, device, test_user.id)
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)

        resp = client.post(
            f"/api/admin/devices/{device.id}/owner",
            json={"owner": clear},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["locker"] is True
        assert body["owner"] == ""
        assert body["status"] == "available"
        assert body["borrower_name"] is None

        db_session.expire_all()
        assert device.status == DeviceStatus.AVAILABLE
        assert device.current_borrower_id is None

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.user_id, t.notes, t.performed_by_id) for t in logs] == [
            (
                TransactionType.RETURN,
                test_user.id,
                "returned to locker via admin",
                admin_user.id,
            ),
        ]


class TestAdminDeviceDeleteApi:
    """Kiosk Admin permanent device deletion (Plan 08).

    DELETE /api/admin/devices/{id} and POST /api/admin/devices/{id}/delete
    remove the locker row, cancel an armed sticker bind for that device,
    broadcast a device_updated SSE with ``deleted: True``, and free the PM
    for immediate re-registration from the catalog.
    """

    def test_delete_requires_session(
        self, client, mock_context, test_devices, db_session
    ):
        """No kiosk session -> 401 for both verbs, nothing changes."""
        device = test_devices[0]
        for verb, url in [
            ("DELETE", f"/api/admin/devices/{device.id}"),
            ("POST", f"/api/admin/devices/{device.id}/delete"),
        ]:
            resp = client.request(verb, url)
            assert resp.status_code == 401
        assert DeviceRepository.find_by_id(db_session, device.id) is not None

    def test_delete_rejects_non_admin(
        self, client, mock_context, test_user, test_devices, db_session
    ):
        """A plain user session -> 403 for both verbs, nothing changes."""
        mock_context.session_mgr.start_session(test_user)
        device = test_devices[0]
        for verb, url in [
            ("DELETE", f"/api/admin/devices/{device.id}"),
            ("POST", f"/api/admin/devices/{device.id}/delete"),
        ]:
            resp = client.request(verb, url)
            assert resp.status_code == 403
        assert DeviceRepository.find_by_id(db_session, device.id) is not None

    def test_delete_unknown_device_is_404(self, client, mock_context, admin_user):
        """An id that does not exist is 404 for both verbs."""
        mock_context.session_mgr.start_session(admin_user)
        assert client.delete("/api/admin/devices/99999").status_code == 404
        assert client.post("/api/admin/devices/99999/delete").status_code == 404

    @pytest.mark.parametrize("verb,suffix", [("delete", ""), ("post", "/delete")])
    def test_both_verbs_delete_cancel_bind_broadcast_sse_and_free_pm(
        self, client, mock_context, admin_user, test_devices, db_session,
        tmp_path, monkeypatch, verb, suffix
    ):
        """Both verbs remove the row, cancel the armed bind, broadcast the
        deleted SSE, and allow re-registering the same PM right away."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        monkeypatch.setattr(
            "smart_locker.sync.location_writeback.schedule_write_location",
            lambda: None,
        )
        db_session.commit()
        mock_context.session_mgr.start_session(admin_user)
        device = test_devices[0]
        mock_context.pending_tag_bind = PendingTagBind(device_id=device.id)
        mock_context.broadcast_sse.side_effect = (
            lambda payload: mock_context.sse_queue.put_nowait(dict(payload))
        )

        resp = client.request(verb, f"/api/admin/devices/{device.id}{suffix}")

        assert resp.status_code == 200
        assert resp.json() == {
            "success": True,
            "deleted": True,
            "id": device.id,
            "device_id": device.id,
            "pm_number": "PM-001",
            "name": "Camera",
            "locker_slot": 1,
        }
        db_session.expunge_all()
        assert DeviceRepository.find_by_id(db_session, device.id) is None
        assert DeviceRepository.find_by_pm(db_session, "PM-001") is None
        # The armed sticker-bind window aimed at the device was cancelled.
        assert mock_context.pending_tag_bind is None

        events = []
        while not mock_context.sse_queue.empty():
            events.append(mock_context.sse_queue.get_nowait())
        assert events == [
            {
                "event": "tag_bind_failed",
                "reason": "Device was deleted.",
            },
            {
                "event": "device_updated",
                "device_id": device.id,
                "pm_number": "PM-001",
                "status": "deleted",
                "owner": "",
                "deleted": True,
            },
        ]

        # The same PM can be re-registered from the catalog immediately.
        mock_context.pending_tag_bind = None
        again = client.post(
            "/api/admin/devices/register",
            json={"pm_number": "PM-001", "locker_slot": device.locker_slot},
        )
        assert again.status_code == 200
        assert again.json()["pm_number"] == "PM-001"
        db_session.expunge_all()
        re_registered = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert re_registered is not None
        assert re_registered.status == DeviceStatus.AVAILABLE
        assert mock_context.pending_tag_bind.device_id == re_registered.id
