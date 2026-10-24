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
    """POST /api/system/time-sync — the LAN bound protects history without ratcheting the clock."""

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
        assert "newest protected transaction" in resp.json()["detail"]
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

    def test_bad_forward_push_does_not_ratchet_the_clock(
        self, lan_client, mock_context, db_session
    ):
        """A 2099 push plus a transaction stamped in that window still lets a truthful LAN sync recover.

        Regression for review finding `system_routes.py:211`: the floor used to
        be the live newest transaction, so the row written after the push
        became the floor and every honest correction was 403 forever.
        """
        _seed_past_transaction(db_session)
        while not mock_context.sse_queue.empty():
            mock_context.sse_queue.get_nowait()

        # 1. A phone with a manually set date pushes the appliance clock to 2099.
        bad_ms = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        bad = lan_client.post("/api/system/time-sync", json={"epoch_ms": bad_ms})
        assert bad.status_code == 200
        assert bad.json()["synced"] is True
        assert get_time_offset_seconds() > 86400

        # 2. A second push (2099 -> 2100) must not raise the recorded floor.
        worse_ms = int(datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) - 1000
        worse = lan_client.post("/api/system/time-sync", json={"epoch_ms": worse_ms})
        assert worse.status_code == 200
        assert worse.json()["synced"] is True

        # 3. A borrow in that window stamps a TransactionLog row with the
        #    jumped clock, which the old live-newest floor promoted to the
        #    floor and thereby locked every honest correction out.
        future_user = UserRepository.create(
            db_session,
            display_name="Future Borrower",
            uid_hmac="clock-future-hmac",
            encrypted_card_uid="clock-future-enc",
        )
        future_device = DeviceRepository.create(
            db_session,
            name="Future Meter",
            device_type="Multimeter",
            pm_number="PM-CLOCK-FUTURE",
            locker_slot=3,
        )
        DeviceRepository.borrow(db_session, future_device, future_user.id)
        future_txn = TransactionRepository.log_borrow(
            db_session, user_id=future_user.id, device_id=future_device.id
        )
        db_session.commit()
        assert future_txn.timestamp.year >= 2099

        # 4. A truthful browser pulls the clock back: 200, offset under 5 s.
        good = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": int(time.time() * 1000)}
        )
        assert good.status_code == 200
        body = good.json()
        assert body["synced"] is True
        assert body["method"] == "memory_offset"
        assert abs(body["drift_seconds"]) > 86400
        assert abs(get_time_offset_seconds()) < 5.0

        # 5. Recovered, the guard is back on the live audit trail: a rewind
        # below the newest row (the 2099 one) is refused again.
        after = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": MIN_VALID_EPOCH_MS}
        )
        assert after.status_code == 403
        assert abs(get_time_offset_seconds()) < 5.0

    def test_forward_jump_from_a_fast_browser_is_pulled_back(
        self, lan_client, db_session
    ):
        """A browser a few minutes fast moves the clock, and a truthful browser then corrects it."""
        _seed_past_transaction(db_session)

        fast_ms = int((time.time() + 240) * 1000)
        fast = lan_client.post("/api/system/time-sync", json={"epoch_ms": fast_ms})
        assert fast.status_code == 200
        assert fast.json()["synced"] is True
        assert get_time_offset_seconds() == pytest.approx(240.0, abs=5.0)

        honest = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": int(time.time() * 1000)}
        )
        assert honest.status_code == 200
        assert honest.json()["drift_seconds"] == pytest.approx(-240.0, abs=5.0)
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

    def test_dashboard_js_surfaces_a_refused_clock_sync(self):
        """A 403/503 refusal is logged and exposed on the header label, not dropped silently."""
        js_path = REPO_ROOT / "smart_locker" / "frontend" / "dashboard.js"
        text = js_path.read_text(encoding="utf-8")

        assert "console.warn('Clock sync refused:'" in text
        assert "Clock sync refused — " in text
        assert "if (stampEl) stampEl.title = '';" in text

