"""
File: test_config_dynamic.py
Description: Tests for the full GET /api/config contract and the dynamic locker
             slot ceiling enforced by the API schemas.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_config_dynamic.py -v
"""

import pytest

from smart_locker.api.app_context import PendingTagBind
from smart_locker.api.schemas import RegisterDeviceRequest, SetSlotRequest
from smart_locker.database.models import UserRole
from smart_locker.database.repositories import DeviceRepository
from smart_locker.services.locker_service import LockerService

CONFIG_KEYS = {
    "asset_label",
    "max_borrows",
    "calibration_warn_days",
    "default_visible_slots",
    "max_locker_slot",
    "pending_bind_ttl_seconds",
    "session_timeout_seconds",
}


class TestConfigContract:
    """GET /api/config exposes every setting and re-reads env on each call."""

    def test_config_exposes_all_keys_with_defaults(self, client, mock_context, monkeypatch):
        """Unset env returns the behavior-preserving defaults."""
        for name in (
            "SMART_LOCKER_ASSET_LABEL",
            "SMART_LOCKER_MAX_BORROWS",
            "SMART_LOCKER_CALIBRATION_WARN_DAYS",
            "SMART_LOCKER_MIN_SLOTS",
            "SMART_LOCKER_MAX_LOCKER_SLOT",
            "SMART_LOCKER_PENDING_BIND_TTL",
            "SMART_LOCKER_SESSION_TIMEOUT",
        ):
            monkeypatch.delenv(name, raising=False)

        resp = client.get("/api/config")

        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == CONFIG_KEYS
        assert body["asset_label"] == "PM number"
        assert body["max_borrows"] == 15
        assert body["calibration_warn_days"] == 14
        assert body["default_visible_slots"] == 12
        assert body["max_locker_slot"] == 500
        assert body["pending_bind_ttl_seconds"] == 60
        assert body["session_timeout_seconds"] == 120

    def test_config_reflects_env_changes_without_restart(self, client, mock_context, monkeypatch):
        """Every key follows its env var on the next request."""
        monkeypatch.setenv("SMART_LOCKER_ASSET_LABEL", "Asset ID")
        monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "7")
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "30")
        monkeypatch.setenv("SMART_LOCKER_MIN_SLOTS", "20")
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "60")
        monkeypatch.setenv("SMART_LOCKER_PENDING_BIND_TTL", "90")
        monkeypatch.setenv("SMART_LOCKER_SESSION_TIMEOUT", "300")

        body = client.get("/api/config").json()

        assert body == {
            "asset_label": "Asset ID",
            "max_borrows": 7,
            "calibration_warn_days": 30,
            "default_visible_slots": 20,
            "max_locker_slot": 60,
            "pending_bind_ttl_seconds": 90,
            "session_timeout_seconds": 300,
        }


class TestDynamicSessionTimeout:
    """GET /api/config exposes the kiosk session idle timeout, clamped at 1."""

    def test_setenv_session_timeout_updates_config(self, client, mock_context, monkeypatch):
        """SMART_LOCKER_SESSION_TIMEOUT=300 reaches the kiosk on the next request."""
        monkeypatch.setenv("SMART_LOCKER_SESSION_TIMEOUT", "300")

        body = client.get("/api/config").json()

        assert body["session_timeout_seconds"] == 300

    @pytest.mark.parametrize("raw", ["0", "-5"])
    def test_session_timeout_below_one_clamps_to_one(self, client, mock_context, monkeypatch, raw):
        """Values below 1 clamp to 1 so the inactivity countdown always arms."""
        monkeypatch.setenv("SMART_LOCKER_SESSION_TIMEOUT", raw)

        body = client.get("/api/config").json()

        assert body["session_timeout_seconds"] == 1


class TestDynamicSlotCeiling:
    """Slot request bodies validate against max_locker_slot() at call time."""

    @pytest.mark.parametrize("model", [RegisterDeviceRequest, SetSlotRequest])
    def test_slot_above_default_ceiling_is_rejected(self, model, monkeypatch):
        """501 is out of range with the default ceiling of 500."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        payload = {"locker_slot": 501}
        if model is RegisterDeviceRequest:
            payload["pm_number"] = "PM-001"
        with pytest.raises(ValueError):
            model(**payload)

    @pytest.mark.parametrize("model", [RegisterDeviceRequest, SetSlotRequest])
    def test_raised_ceiling_applies_without_restart(self, model, monkeypatch):
        """Raising the env ceiling makes 550 valid immediately."""
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "600")
        payload = {"locker_slot": 550}
        if model is RegisterDeviceRequest:
            payload["pm_number"] = "PM-001"
        assert model(**payload).locker_slot == 550

    def test_slot_below_one_is_rejected(self):
        """Slots start at 1."""
        with pytest.raises(ValueError):
            SetSlotRequest(locker_slot=0)


class TestDynamicBorrowLimitAndBindTtl:
    """LockerService and PendingTagBind dynamically honor runtime env overrides."""

    def test_setenv_max_borrows_enforced_by_config_and_locker_service(
        self, client, mock_context, test_user, test_devices, db_session, monkeypatch
    ):
        """Setting SMART_LOCKER_MAX_BORROWS=2 updates GET /api/config and borrow_device."""
        monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "2")

        cfg = client.get("/api/config").json()
        assert cfg["max_borrows"] == 2

        extra = DeviceRepository.create(
            db_session,
            name="Extra Meter",
            device_type="Tool",
            pm_number="PM-EXTRA",
            locker_slot=10,
        )
        db_session.commit()

        user_session = mock_context.session_mgr.start_session(test_user)
        assert LockerService.borrow_device(db_session, user_session, test_devices[0].id)
        assert LockerService.borrow_device(db_session, user_session, test_devices[1].id)

        third = LockerService.borrow_device(db_session, user_session, extra.id)
        assert not third
        assert third.reason == "borrow limit reached (2/2)"

    def test_setenv_pending_bind_ttl_updates_dashboard_bind_and_expiry(
        self, client, mock_context, test_devices, monkeypatch
    ):
        """Setting SMART_LOCKER_PENDING_BIND_TTL=90 updates bind-tag expires_in and PendingTagBind.is_expired."""
        monkeypatch.setenv("SMART_LOCKER_PENDING_BIND_TTL", "90")
        mock_context.pending_tag_bind = None

        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": test_devices[0].pm_number},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["expires_in"] == 90

        bind = PendingTagBind(device_id=test_devices[0].id)
        bind.created_at -= 75
        assert bind.is_expired is False

        bind.created_at -= 20
        assert bind.is_expired is True

    def test_setenv_pending_bind_ttl_agrees_across_config_admin_and_dashboard(
        self, client, mock_context, test_user, test_devices, db_session, monkeypatch
    ):
        """GET /api/config, admin register-device, admin bind-tag, and dashboard bind-tag all return the same TTL."""
        monkeypatch.setenv("SMART_LOCKER_PENDING_BIND_TTL", "75")

        cfg = client.get("/api/config").json()
        assert cfg["pending_bind_ttl_seconds"] == 75

        test_user.role = UserRole.ADMIN
        db_session.commit()
        mock_context.session_mgr.start_session(test_user)
        mock_context.pending_tag_bind = None

        monkeypatch.setattr(
            "smart_locker.api.admin_routes.DeviceRegistrationService.register_and_commit",
            lambda db, pm, slot: test_devices[0],
        )
        reg_resp = client.post(
            "/api/admin/devices/register",
            json={"pm_number": test_devices[0].pm_number, "locker_slot": 1},
        )
        assert reg_resp.status_code == 200
        reg_body = reg_resp.json()
        assert reg_body["expires_in"] == 75

        mock_context.pending_tag_bind = None
        admin_bind_resp = client.post(
            f"/api/admin/devices/{test_devices[0].id}/bind-tag"
        )
        assert admin_bind_resp.status_code == 200
        admin_bind_body = admin_bind_resp.json()
        assert admin_bind_body["expires_in"] == 75

        mock_context.session_mgr.end_session()
        mock_context.pending_tag_bind = None
        dash_bind_resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": test_devices[0].pm_number},
        )
        assert dash_bind_resp.status_code == 200
        dash_bind_body = dash_bind_resp.json()
        assert dash_bind_body["expires_in"] == 75

        assert (
            cfg["pending_bind_ttl_seconds"]
            == reg_body["expires_in"]
            == admin_bind_body["expires_in"]
            == dash_bind_body["expires_in"]
            == 75
        )
