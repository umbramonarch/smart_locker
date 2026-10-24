"""
File: test_system_routes.py
Description: API tests for POST /api/system/time-sync, GET /api/health monotonic
             uptime resilience across clock syncs, and dashboard.js automatic
             browser clock sync wiring.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_system_routes.py -v
"""

import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.services.time_sync import (
    MAX_VALID_EPOCH_MS,
    MIN_VALID_EPOCH_MS,
    get_time_offset_seconds,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _seed_past_transaction(db_session, minutes_ago: int = 30):
    """Create one user/device/borrow transaction stamped ``minutes_ago`` in the past."""
    user = UserRepository.create(
        db_session,
        display_name="Clock Boundary User",
        uid_hmac="clock-boundary-hmac",
        encrypted_card_uid="clock-boundary-enc",
    )
    device = DeviceRepository.create(
        db_session,
        name="Clock Boundary Meter",
        device_type="Multimeter",
        pm_number="PM-CLOCK-BOUNDARY",
        locker_slot=2,
    )
    DeviceRepository.borrow(db_session, device, user.id)
    txn = TransactionRepository.log_borrow(
        db_session, user_id=user.id, device_id=device.id
    )
    txn.timestamp = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    db_session.commit()
    return txn


class TestSystemTimeSyncRoute:
    """POST /api/system/time-sync — public browser clock sync endpoint."""

    def test_time_sync_when_drifted_returns_synced_true_and_updates_calibration(
        self, lan_client, mock_context, db_session
    ):
        """A LAN browser posting a +3 day clock syncs the server and updates dashboard calibration."""
        due_in_two_days = date.today() + timedelta(days=2)
        DeviceRepository.create(
            db_session,
            name="Scoped Cal Meter",
            device_type="Multimeter",
            pm_number="PM-SYNC-01",
            locker_slot=1,
            calibration_due=due_in_two_days,
        )
        db_session.commit()

        # Before time sync: device is due in 2 days (due_soon)
        before_devices = lan_client.get("/api/dashboard/devices").json()
        assert len(before_devices) == 1
        assert before_devices[0]["calibration_days_left"] == 2
        assert before_devices[0]["calibration_state"] == "due_soon"

        # Drain any prior SSE events
        while not mock_context.sse_queue.empty():
            mock_context.sse_queue.get_nowait()

        # Simulate browser clock +3 days ahead
        drifted_ms = int((time.time() + 3 * 86400) * 1000)
        resp = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": drifted_ms, "iso": "2026-10-27T12:00:00.000Z"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["synced"] is True
        assert body["method"] == "memory_offset"
        assert isinstance(body["server_time"], str)
        assert body["drift_seconds"] == pytest.approx(3 * 86400, abs=5.0)

        # Verify SSE device_updated nudge was broadcast so open kiosk screens refresh
        assert not mock_context.sse_queue.empty()
        sse_event = mock_context.sse_queue.get_nowait()
        assert sse_event == {"event": "device_updated", "time_synced": True}

        # Dashboard devices endpoint immediately reflects the synced date (-1 days -> overdue)
        after_devices = lan_client.get("/api/dashboard/devices").json()
        assert len(after_devices) == 1
        assert after_devices[0]["calibration_days_left"] == -1
        assert after_devices[0]["calibration_state"] == "overdue"

    def test_time_sync_within_threshold_returns_synced_false_and_no_sse(
        self, lan_client, mock_context
    ):
        """A client clock within ±5 seconds returns synced=False and emits no SSE event."""
        while not mock_context.sse_queue.empty():
            mock_context.sse_queue.get_nowait()

        now_ms = int(time.time() * 1000)
        resp = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": now_ms},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["synced"] is False
        assert body["method"] == "none"
        assert isinstance(body["server_time"], str)
        assert mock_context.sse_queue.empty()

    @pytest.mark.parametrize(
        "invalid_payload",
        [
            {"epoch_ms": MIN_VALID_EPOCH_MS - 1},  # pre-2025
            {"epoch_ms": 1_000_000_000_000},  # 2001-09-09
            {"epoch_ms": MAX_VALID_EPOCH_MS + 1},  # post-2100
            {"epoch_ms": 5_000_000_000_000},  # 2128
            {},  # missing epoch_ms
            {"epoch_ms": "not-an-int"},
        ],
    )
    def test_time_sync_out_of_bounds_returns_422(
        self, lan_client, invalid_payload
    ):
        """Pre-2025, post-2100, or malformed epoch_ms payloads are rejected with 422."""
        resp = lan_client.post("/api/system/time-sync", json=invalid_payload)
        assert resp.status_code == 422

    def test_time_sync_service_value_error_maps_to_422(
        self, lan_client, monkeypatch
    ):
        """A ValueError from sync_time_from_client maps to HTTP 422."""

        def _raise_bad_time(_epoch_ms: int):
            raise ValueError("epoch_ms rejected by service")

        monkeypatch.setattr(
            "smart_locker.api.system_routes.sync_time_from_client",
            _raise_bad_time,
        )
        resp = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int(time.time() * 1000)},
        )
        assert resp.status_code == 422
        assert "epoch_ms rejected by service" in resp.json()["detail"]

    def test_health_uptime_remains_non_negative_across_clock_sync(
        self, lan_client
    ):
        """GET /api/health uptime_seconds uses monotonic clock and is unaffected by time-sync."""
        drifted_ms = int((time.time() + 10 * 86400) * 1000)
        sync_resp = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": drifted_ms}
        )
        assert sync_resp.status_code == 200
        assert sync_resp.json()["synced"] is True

        health_resp = lan_client.get("/api/health")
        assert health_resp.status_code == 200
        uptime = health_resp.json()["uptime_seconds"]
        assert isinstance(uptime, (int, float))
        assert 0.0 <= uptime < 3600.0


class TestSystemTimeSyncLanBackdatingBound:
    """POST /api/system/time-sync — non-loopback callers cannot rewind past recorded history."""

    def test_lan_backdate_below_newest_transaction_is_refused(
        self, lan_client, mock_context, db_session
    ):
        """A LAN browser posting 2025-01-01 is refused (403) and the clock/SSE stay untouched."""
        _seed_past_transaction(db_session)
        while not mock_context.sse_queue.empty():
            mock_context.sse_queue.get_nowait()

        resp = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": MIN_VALID_EPOCH_MS}
        )

        assert resp.status_code == 403
        assert "newest recorded transaction" in resp.json()["detail"]
        assert get_time_offset_seconds() == 0.0
        assert mock_context.sse_queue.empty()

        # A forward correction (the legitimate post-power-off direction) from
        # the same LAN browser is still accepted.
        forward_ms = int((time.time() + 3600) * 1000)
        ok_resp = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": forward_ms}
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["synced"] is True
        assert ok_resp.json()["method"] == "memory_offset"

    def test_kiosk_local_backdate_is_allowed(self, client, db_session):
        """The loopback (kiosk-local) caller may correct the clock in either direction."""
        _seed_past_transaction(db_session)

        resp = client.post(
            "/api/system/time-sync", json={"epoch_ms": MIN_VALID_EPOCH_MS}
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["synced"] is True
        assert body["method"] == "memory_offset"

    def test_lan_can_pull_back_a_clock_left_ahead_of_recorded_history(
        self, lan_client, db_session
    ):
        """A clock pushed far ahead by a bad phone can be corrected from the LAN (target is after the newest transaction)."""
        _seed_past_transaction(db_session)

        # A phone with a manually set date pushes the clock to 2099 (forward,
        # accepted by the bound), and the offset fallback keeps track of it.
        bad_ms = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        bad = lan_client.post("/api/system/time-sync", json={"epoch_ms": bad_ms})
        assert bad.status_code == 200
        assert bad.json()["synced"] is True
        assert get_time_offset_seconds() > 86400

        # A truthful browser pulls the clock back: the proposed time is later
        # than the newest transaction, so the bound allows the recovery.
        good_ms = int(time.time() * 1000)
        good = lan_client.post("/api/system/time-sync", json={"epoch_ms": good_ms})

        assert good.status_code == 200
        assert good.json()["synced"] is True
        assert abs(good.json()["drift_seconds"]) > 86400
        assert abs(get_time_offset_seconds()) < 5.0


class TestDashboardFrontendTimeSyncWiring:
    """Verify smart_locker/frontend/dashboard.js wires automatic browser time sync."""

    def test_dashboard_js_posts_time_sync_on_load_interval_and_visibility(self):
        """dashboard.js defines syncServerClock, TIME_SYNC_MS (15 min), and calls /api/system/time-sync."""
        js_path = REPO_ROOT / "smart_locker" / "frontend" / "dashboard.js"
        text = js_path.read_text(encoding="utf-8")

        assert "const TIME_SYNC_MS = 15 * 60 * 1000;" in text
        assert "async function syncServerClock()" in text
        assert "'/api/system/time-sync'" in text
        assert "epoch_ms: Date.now()" in text
        assert "setInterval(syncServerClock, TIME_SYNC_MS);" in text
        assert "data && data.synced" in text
