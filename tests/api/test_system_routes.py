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
    get_lan_forward_anchor_clock,
    get_lan_forward_floor_epoch,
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


def _seed_jumped_transaction(db_session, tag: str, slot: int):
    """Borrow a new device, stamping the row with the current (jumped) clock.

    Mirrors a real kiosk tap during a bad clock window: `TransactionLog`
    defaults come from `domain.dates.utc_now` -> `time_sync.now_utc`, so the
    row lands at whatever the appliance clock says right now.
    """
    user = UserRepository.create(
        db_session,
        display_name=f"Jumped Borrower {tag}",
        uid_hmac=f"clock-jumped-hmac-{tag}",
        encrypted_card_uid=f"clock-jumped-enc-{tag}",
    )
    device = DeviceRepository.create(
        db_session,
        name=f"Jumped Meter {tag}",
        device_type="Multimeter",
        pm_number=f"PM-CLOCK-JUMPED-{tag}",
        locker_slot=slot,
    )
    DeviceRepository.borrow(db_session, device, user.id)
    txn = TransactionRepository.log_borrow(
        db_session, user_id=user.id, device_id=device.id
    )
    db_session.commit()
    return txn


def _synced_ok(client, epoch_ms: int):
    """POST one clock sync and assert it was accepted and applied."""
    resp = client.post("/api/system/time-sync", json={"epoch_ms": epoch_ms})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["synced"] is True
    return body


def _truthful_ms() -> int:
    """The epoch a correct browser would post right now."""
    return int(time.time() * 1000)


def _pretend_just_booted(monkeypatch, uptime_seconds: float = 60.0) -> None:
    """Make ``time.monotonic()`` look boot-relative, as it does on the Pi.

    The catch-up re-anchor is limited to a forward-jump chain opened right
    after boot (the only chain whose baseline is short by the power-off
    duration), and a test host has usually been up for days, so the uptime the
    service reads has to be simulated. The fake still advances with real time,
    because the same value drives the elapsed-monotonic anchor.
    """
    real_monotonic = time.monotonic
    base = real_monotonic()
    monkeypatch.setattr(
        "smart_locker.services.time_sync.time.monotonic",
        lambda: uptime_seconds + (real_monotonic() - base),
    )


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

        Covers review findings `system_routes.py:211` (the floor used to be the
        live newest transaction) and `system_routes.py:205` (after the first
        correction the next push used a mis-stamped row as its floor).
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
        assert _synced_ok(lan_client, worse_ms)

        # 3. A borrow in that window stamps a TransactionLog row with the
        #    jumped clock, which a live-newest floor would promote to the
        #    floor and thereby lock every honest correction out.
        assert _seed_jumped_transaction(db_session, "A", slot=3).timestamp.year >= 2099

        # 4. A truthful browser pulls the clock back: 200, offset under 5 s.
        body = _synced_ok(lan_client, _truthful_ms())
        assert body["method"] == "memory_offset"
        assert abs(body["drift_seconds"]) > 86400
        assert abs(get_time_offset_seconds()) < 5.0

        # 5. Recovered, the guard is back on the trustworthy audit trail: a
        # rewind below real history (the seeded T-30 min row) is still 403.
        after = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": MIN_VALID_EPOCH_MS}
        )
        assert after.status_code == 403
        assert abs(get_time_offset_seconds()) < 5.0

        # 6. The phone's still-open dashboard tab polls 2099 again. The
        #    2099-stamped row from step 3 is now *newer than the clock*, so it
        #    must never become this jump's floor (review `system_routes.py:205`)
        #    and a truthful sync must still recover.
        assert _synced_ok(lan_client, bad_ms)
        assert get_time_offset_seconds() > 86400

        second = _synced_ok(lan_client, _truthful_ms())
        assert second["method"] == "memory_offset"
        assert abs(second["drift_seconds"]) > 86400
        assert abs(get_time_offset_seconds()) < 5.0

    def test_two_bad_push_and_tap_cycles_keep_recovering(
        self, lan_client, db_session
    ):
        """Two full push -> tap -> correction cycles each recover, so poisoned rows never become a floor.

        Regression for review finding `system_routes.py:205`: with only the
        pre-jump snapshot, the first correction cleared it and the *next* push
        recorded the mis-stamped row as its floor, pinning the clock in the
        future with no LAN way back.
        """
        _seed_past_transaction(db_session)
        bad_ms = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)

        for cycle in ("A", "B"):
            # Bad push, then a kiosk tap stamped with the jumped clock.
            assert _synced_ok(lan_client, bad_ms)
            jumped = _seed_jumped_transaction(db_session, cycle, slot=4)
            assert jumped.timestamp.year >= 2099

            # A truthful browser always gets the clock back.
            corrected = _synced_ok(lan_client, _truthful_ms())
            assert corrected["method"] == "memory_offset"
            assert abs(corrected["drift_seconds"]) > 86400
            assert abs(get_time_offset_seconds()) < 5.0

            # Real history stays protected: a rewind below the seeded row is
            # still refused while the clock is truthful.
            refused = lan_client.post(
                "/api/system/time-sync", json={"epoch_ms": MIN_VALID_EPOCH_MS}
            )
            assert refused.status_code == 403
            assert abs(get_time_offset_seconds()) < 5.0

    def test_repeated_fast_browser_after_a_correction_still_recovers(
        self, lan_client, db_session
    ):
        """A browser that stays minutes fast cannot pin the clock after a correction cleared the snapshot."""
        _seed_past_transaction(db_session)
        fast_ms = int((time.time() + 240) * 1000)

        # Fast push, a tap in that window, then the truthful correction.
        assert _synced_ok(lan_client, fast_ms)
        assert _seed_jumped_transaction(db_session, "FAST", slot=5).timestamp > (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        )
        corrected = _synced_ok(lan_client, _truthful_ms())
        assert corrected["drift_seconds"] == pytest.approx(-240.0, abs=10.0)
        assert abs(get_time_offset_seconds()) < 5.0

        # The same fast browser posts again: still recoverable.
        assert _synced_ok(lan_client, fast_ms)
        again = _synced_ok(lan_client, _truthful_ms())
        assert again["drift_seconds"] == pytest.approx(-240.0, abs=10.0)
        assert abs(get_time_offset_seconds()) < 5.0

    def test_partial_rewind_keeps_the_snapshot_until_a_real_correction(
        self, lan_client, db_session
    ):
        """A 2099 -> 2098 rewind keeps the snapshot, so a tap in that window cannot re-pin the clock.

        Exact six-step sequence from review finding `system_routes.py:315`::
            2099 push -> 2098 push -> borrow -> truthful sync -> 2099 push
            -> truthful sync

        The 2098 push is a rewind that lands *above* the pre-jump clock, so it
        must not retire the snapshot: the appliance is still ~72 years fast, and
        a borrow in that window stamps a poison row that the live-path cutoff
        (2098 + 5 s) happily accepts.
        """
        _seed_past_transaction(db_session)
        assert get_lan_forward_floor_epoch() is None
        ms_2099 = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ms_2098 = int(datetime(2098, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)

        # 1. Phone A at 2099: forward jump, snapshot = real history.
        assert _synced_ok(lan_client, ms_2099)["method"] == "memory_offset"
        snapshot = get_lan_forward_floor_epoch()
        assert snapshot is not None
        assert snapshot < time.time()

        # 2. Phone B at 2098: a legal rewind (above the floor) that is still
        #    ~72 years ahead of real time. `drift_seconds` is negative, but the
        #    snapshot must survive because the clock is not fixed yet.
        partial = _synced_ok(lan_client, ms_2098)
        assert partial["drift_seconds"] < 0
        assert get_lan_forward_floor_epoch() == snapshot

        # 3. A kiosk borrow stamps a row at 2098.
        jumped = _seed_jumped_transaction(db_session, "PARTIAL", slot=6)
        assert jumped.timestamp.year == 2098

        # 4. A truthful browser takes the rewind path against the retained
        #    snapshot and recovers.
        first = _synced_ok(lan_client, _truthful_ms())
        assert first["method"] == "memory_offset"
        assert first["drift_seconds"] < 0
        assert abs(get_time_offset_seconds()) < 5.0
        # The clock is back at real time, so the chain is settled and retired.
        assert get_lan_forward_floor_epoch() is None

        # 5. Phone A's still-open tab polls 2099 again: the snapshot must be
        #    the real history, never the 2098 poison row.
        assert _synced_ok(lan_client, ms_2099)
        snapshot_again = get_lan_forward_floor_epoch()
        assert snapshot_again is not None
        assert snapshot_again == pytest.approx(snapshot, abs=5.0)

        # 6. A truthful browser still recovers, again.
        second = _synced_ok(lan_client, _truthful_ms())
        assert second["drift_seconds"] < 0
        assert abs(get_time_offset_seconds()) < 5.0
        assert get_lan_forward_floor_epoch() is None

    def test_far_future_chain_cannot_be_walked_down_by_small_rewinds(
        self, lan_client, db_session
    ):
        """Small rewinds can re-anchor a stale catch-up baseline, never a far-future bad push.

        Re-anchoring on small skew is what drains the post-power-off chain, so
        it must not become a way to walk a wrong future clock back an hour at a
        time: that would retire the snapshot while the appliance is still
        decades fast, which is the pin the previous rounds closed.
        """
        _seed_past_transaction(db_session)
        ms_2099 = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert _synced_ok(lan_client, ms_2099)
        friday_floor = get_lan_forward_floor_epoch()
        assert friday_floor is not None
        anchor = get_lan_forward_anchor_clock()
        assert anchor is not None

        # Two one-hour steps down from 2099: legal rewinds, both still decades
        # past the catch-up window, so neither re-anchors nor retires.
        assert _synced_ok(lan_client, ms_2099 - 3600 * 1000)
        assert _synced_ok(lan_client, ms_2099 - 7200 * 1000)
        assert get_lan_forward_floor_epoch() == friday_floor
        assert get_lan_forward_anchor_clock() == anchor

        # A tap in that window must not become a floor.
        assert _seed_jumped_transaction(db_session, "WALK", slot=11).timestamp.year >= 2099

        # A truthful browser still recovers, and the chain then retires.
        corrected = _synced_ok(lan_client, _truthful_ms())
        assert corrected["drift_seconds"] < 0
        assert abs(get_time_offset_seconds()) < 5.0
        assert get_lan_forward_floor_epoch() is None

    def test_mid_run_bad_push_cannot_be_walked_down_either(
        self, lan_client, db_session, monkeypatch
    ):
        """Only a chain opened right after boot may re-anchor; a later bad push stays armed.

        The re-anchor exists because `fake-hwclock` makes the *post-boot* chain's
        baseline short by the outage. A chain opened while the appliance had been
        up for days was started from a clock that already claimed to be current,
        so it is a bad push: letting small rewinds re-anchor it would retire the
        snapshot while the clock was still ahead, and the rows stamped after that
        would pin the live floor. Here the appliance has been up for a week.
        """
        _pretend_just_booted(monkeypatch, uptime_seconds=7 * 86400.0)
        _seed_past_transaction(db_session)
        ms_20d = int((time.time() + 20 * 86400) * 1000)
        assert _synced_ok(lan_client, ms_20d)
        friday_floor = get_lan_forward_floor_epoch()
        assert friday_floor is not None
        anchor = get_lan_forward_anchor_clock()

        # Two one-hour rewinds: both legal, neither re-anchors nor retires.
        assert _synced_ok(lan_client, ms_20d - 3600 * 1000)
        assert _synced_ok(lan_client, ms_20d - 7200 * 1000)
        assert get_lan_forward_floor_epoch() == friday_floor
        assert get_lan_forward_anchor_clock() == anchor

    def test_in_band_repeat_push_never_retires_the_snapshot(
        self, lan_client, db_session
    ):
        """Two wrong browsers agreeing on 2099 must not retire the snapshot via the dead band.

        A sync that lands in the ±5 s dead band looks "already synced", so
        retiring on it would let the next truthful sync fall through to the
        live path, whose cutoff (2099 + 5 s) accepts the poison rows and pins
        the clock. The chain is therefore retired only by a real correction.
        """
        _seed_past_transaction(db_session)
        ms_2099 = int(datetime(2099, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)

        assert _synced_ok(lan_client, ms_2099)
        snapshot = get_lan_forward_floor_epoch()
        assert snapshot is not None

        # Same phone polls 15 minutes later (dead band against the jumped clock).
        repeat = lan_client.post("/api/system/time-sync", json={"epoch_ms": ms_2099})
        assert repeat.status_code == 200
        assert repeat.json()["synced"] is False
        assert repeat.json()["method"] == "none"
        assert get_lan_forward_floor_epoch() == snapshot

        # A tap in the jumped window, then the truthful correction: still 200.
        assert _seed_jumped_transaction(db_session, "INBAND", slot=7).timestamp.year == 2099
        assert _synced_ok(lan_client, _truthful_ms())["drift_seconds"] < 0
        assert abs(get_time_offset_seconds()) < 5.0

    def test_weekend_power_off_catch_up_re_arms_the_live_floor(
        self, lan_client, client, db_session, monkeypatch
    ):
        """A weekend-long power-off catch-up drains after one normal PC correction, so post-boot rows stay protected.

        Review finding `time_sync.py:227`: `fake-hwclock` restores the time
        saved at shutdown, so the catch-up baseline is behind real time by the
        whole power-off duration (not "up to an hour"). A truthful catch-up then
        lands far above `baseline + 5 s` and never retires, which leaves the LAN
        floor at the pre-power-off snapshot and lets rows written since boot be
        backdated over until a restart.

        Sequence: Friday row -> Monday boot (stale) -> truthful catch-up ->
        Monday borrow -> a PC 2 min fast -> a PC 2 min slow -> yesterday-dated
        phone.
        """
        _pretend_just_booted(monkeypatch)
        _seed_past_transaction(db_session, minutes_ago=60 * 60)  # Friday, 60 h ago

        # The Pi boots with the shutdown clock: 60 h behind real time.
        stale_ms = int((time.time() - 60 * 3600) * 1000)
        assert _synced_ok(client, stale_ms)["method"] == "memory_offset"
        assert get_time_offset_seconds() == pytest.approx(-60 * 3600.0, abs=60.0)
        stale_anchor = get_lan_forward_floor_epoch()
        assert stale_anchor is None

        # 1. A truthful dashboard catches the clock up. The snapshot is the
        #    Friday row, and the baseline is now stale by the whole outage.
        caught_up = _synced_ok(lan_client, _truthful_ms())
        assert caught_up["drift_seconds"] == pytest.approx(60 * 3600.0, abs=60.0)
        friday_floor = get_lan_forward_floor_epoch()
        assert friday_floor is not None
        anchor_after_catch_up = get_lan_forward_anchor_clock()
        assert anchor_after_catch_up is not None
        assert anchor_after_catch_up < time.time() - 60 * 3600 + 120

        # 2. A kiosk borrow is stamped Monday (real time), i.e. *after* the
        #    Friday snapshot and therefore not protected by it.
        monday_txn = _seed_jumped_transaction(db_session, "MONDAY", slot=8)
        assert monday_txn.timestamp > datetime(2026, 1, 1, tzinfo=timezone.utc)

        # 3. An office PC two minutes fast pushes. That small forward skew is
        #    evidence the clock is near real time, so the stale baseline moves
        #    forward; the Friday floor itself is untouched.
        assert _synced_ok(lan_client, int((time.time() + 120) * 1000))
        assert get_lan_forward_floor_epoch() == friday_floor
        advanced = get_lan_forward_anchor_clock()
        assert advanced is not None
        assert advanced > anchor_after_catch_up + 60 * 3600 - 120

        # 4. A truthful PC corrects the 2-minute skew. Now that the baseline is
        #    real time, this genuine correction retires the chain and re-arms the
        #    live floor over the Monday borrow (at `be65060` any rewind did this;
        #    the partial-rewind fix had removed it entirely, and at 0d8f818 the
        #    stale baseline made retirement impossible until a restart).
        corrected = _synced_ok(lan_client, _truthful_ms())
        assert corrected["drift_seconds"] == pytest.approx(-120.0, abs=10.0)
        assert get_lan_forward_floor_epoch() is None

        # 5. A phone with yesterday's date is now refused: it would land below
        #    the Monday borrow, and at 0d8f818 this returned 200.
        refused = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert refused.status_code == 403
        assert "newest protected transaction" in refused.json()["detail"]
        assert abs(get_time_offset_seconds()) < 60.0

    def test_weekend_catch_up_reanchors_on_a_small_rewind_too(
        self, lan_client, client, db_session, monkeypatch
    ):
        """A small rewind alone (no fast PC) re-anchors, and the next correction drains the chain.

        Covers the other real arrival order: the first correction after the
        catch-up is a PC a couple of minutes slow, which is a rewind and must
        re-baseline rather than retire (the clock was already real, but the
        snapshot is what protects the pre-power-off history).
        """
        _pretend_just_booted(monkeypatch)
        _seed_past_transaction(db_session, minutes_ago=60 * 60)
        assert _synced_ok(client, int((time.time() - 60 * 3600) * 1000))
        assert _synced_ok(lan_client, _truthful_ms())
        friday_floor = get_lan_forward_floor_epoch()
        assert friday_floor is not None
        _seed_jumped_transaction(db_session, "SLOW", slot=10)

        # A PC 90 s slow rewinds: not retired yet (stale baseline), but re-anchored.
        slow = _synced_ok(lan_client, int((time.time() - 90) * 1000))
        assert slow["drift_seconds"] < 0
        assert get_lan_forward_floor_epoch() == friday_floor
        assert get_lan_forward_anchor_clock() is not None

        # A second PC 2 min slow now lands at or below that baseline, which is a
        # genuine correction, so the chain retires and the live floor re-arms.
        assert _synced_ok(lan_client, int((time.time() - 120) * 1000))
        assert get_lan_forward_floor_epoch() is None
        assert abs(get_time_offset_seconds()) < 180.0

    def test_post_power_off_window_before_a_small_correction_is_a_residual(
        self, lan_client, client, db_session
    ):
        """Between the catch-up and the first small correction the pre-power-off floor still applies (documented).

        This pins the residual ADR 0008 Consequences describe: while the
        catch-up chain is open, a rewind that stays above the pre-power-off
        snapshot is accepted. The exposure is one correction wide, not until
        restart, because any small skew re-anchors the baseline.
        """
        _seed_past_transaction(db_session, minutes_ago=60 * 60)
        stale_ms = int((time.time() - 60 * 3600) * 1000)
        assert _synced_ok(client, stale_ms)["method"] == "memory_offset"
        assert _synced_ok(lan_client, _truthful_ms())
        _seed_jumped_transaction(db_session, "GAP", slot=9)

        # Above the Friday snapshot but below Monday's borrow: accepted, and
        # advertised as the residual rather than as protection.
        allowed = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert allowed.status_code == 200
        assert allowed.json()["synced"] is True

    def test_post_power_off_forward_jump_never_blocks_a_truthful_sync(
        self, lan_client, client, db_session
    ):
        """A stale post-power-off clock (simulated via loopback) still syncs forward, and later truthful LAN syncs pass.

        After a power-off `fake-hwclock` restores the clock saved at shutdown, so
        the first *truthful* jump is forward. The snapshot taken then is
        anchored to the stale clock and lingers until a small correction
        re-anchors it (ADR 0008 residual), but it must never refuse a truthful
        browser.
        """
        _seed_past_transaction(db_session)

        # Simulate the stale Pi clock: the kiosk (loopback) pulls it an hour back.
        stale_ms = int((time.time() - 3600) * 1000)
        assert _synced_ok(client, stale_ms)["method"] == "memory_offset"
        assert get_time_offset_seconds() == pytest.approx(-3600.0, abs=10.0)

        # The first truthful dashboard browser jumps forward to real time.
        jumped = _synced_ok(lan_client, _truthful_ms())
        assert jumped["drift_seconds"] == pytest.approx(3600.0, abs=30.0)
        assert abs(get_time_offset_seconds()) < 5.0

        # The snapshot lingers (documented residual) ...
        assert get_lan_forward_floor_epoch() is not None

        # ... yet truthful syncs are never refused.
        again = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": _truthful_ms()}
        )
        assert again.status_code == 200
        assert again.json()["synced"] is False
        assert again.json()["method"] == "none"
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

    def test_dashboard_js_formats_non_string_error_detail(self):
        """A 422 sends `detail` as a list, so the refusal text is flattened instead of `[object Object]`."""
        js_path = REPO_ROOT / "smart_locker" / "frontend" / "dashboard.js"
        text = js_path.read_text(encoding="utf-8")

        assert "function clockSyncErrorText(body, status)" in text
        assert "if (typeof detail === 'string' && detail.trim()) return detail.trim();" in text
        assert "if (Array.isArray(detail))" in text
        assert "return 'HTTP ' + status;" in text
        # The refusal message must come from the formatter, never raw `detail`.
        assert "const reason = clockSyncErrorText(err, res.status);" in text
        assert "const reason = (err && err.detail)" not in text
        # And the fetch body must be parsed as null (not {}) so the formatter
        # can fall back cleanly on an empty/non-JSON body.
        assert "const err = await res.json().catch(() => null);" in text

