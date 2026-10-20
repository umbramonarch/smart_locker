"""
File: test_config_dynamic.py
Description: Tests for the full GET /api/config contract and the dynamic locker
             slot ceiling enforced by the API schemas.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_config_dynamic.py -v
"""

import pytest

from smart_locker.api.schemas import RegisterDeviceRequest, SetSlotRequest

CONFIG_KEYS = {
    "asset_label",
    "max_borrows",
    "calibration_warn_days",
    "default_visible_slots",
    "max_locker_slot",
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
        ):
            monkeypatch.delenv(name, raising=False)

        resp = client.get("/api/config")

        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == CONFIG_KEYS
        assert body["asset_label"] == "PM number"
        assert body["max_borrows"] == 5
        assert body["calibration_warn_days"] == 14
        assert body["default_visible_slots"] == 12
        assert body["max_locker_slot"] == 48

    def test_config_reflects_env_changes_without_restart(self, client, mock_context, monkeypatch):
        """Every key follows its env var on the next request."""
        monkeypatch.setenv("SMART_LOCKER_ASSET_LABEL", "Asset ID")
        monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "7")
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "30")
        monkeypatch.setenv("SMART_LOCKER_MIN_SLOTS", "20")
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "60")

        body = client.get("/api/config").json()

        assert body == {
            "asset_label": "Asset ID",
            "max_borrows": 7,
            "calibration_warn_days": 30,
            "default_visible_slots": 20,
            "max_locker_slot": 60,
        }


class TestDynamicSlotCeiling:
    """Slot request bodies validate against max_locker_slot() at call time."""

    @pytest.mark.parametrize("model", [RegisterDeviceRequest, SetSlotRequest])
    def test_slot_above_default_ceiling_is_rejected(self, model, monkeypatch):
        """49 is out of range with the default ceiling of 48."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        payload = {"locker_slot": 49}
        if model is RegisterDeviceRequest:
            payload["pm_number"] = "PM-001"
        with pytest.raises(ValueError):
            model(**payload)

    @pytest.mark.parametrize("model", [RegisterDeviceRequest, SetSlotRequest])
    def test_raised_ceiling_applies_without_restart(self, model, monkeypatch):
        """Raising the env ceiling makes 49 valid immediately."""
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "60")
        payload = {"locker_slot": 49}
        if model is RegisterDeviceRequest:
            payload["pm_number"] = "PM-001"
        assert model(**payload).locker_slot == 49

    def test_slot_below_one_is_rejected(self):
        """Slots start at 1."""
        with pytest.raises(ValueError):
            SetSlotRequest(locker_slot=0)
