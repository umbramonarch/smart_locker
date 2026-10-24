"""
File: test_system_routes.py
Description: API tests for POST /api/system/time-sync, GET /api/health monotonic
             uptime resilience across clock syncs, and dashboard.js automatic
             browser clock sync wiring.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_system_routes.py -v
"""

import time
from datetime import datetime, timedelta, timezone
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
    reset_time_offset,
)
from tests.test_time_sync import PLUS_THREE_DAY_LOCAL_DATE_SHIFTS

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


def _epoch_utc(value: datetime) -> float:
    """Epoch seconds for a stored (naive UTC) or aware UTC timestamp."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).timestamp()
    return value.timestamp()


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
        """A LAN browser posting a +3 day clock syncs the server and updates dashboard calibration.

        The drift is three days of *UTC*, so the shifted local date is derived
        from the same instant arithmetic the service uses: a DST change inside
        the window moves the local calendar date by two days (offset grows) or
        four days (offset shrinks) instead of three.
        """
        base_utc = datetime.now(timezone.utc)
        due_in_two_days = base_utc.astimezone().date() + timedelta(days=2)
        expected_days_left = (
            due_in_two_days - (base_utc + timedelta(days=3)).astimezone().date()
        ).days
        # -1 normally; 0 across a fall-back, -2 across a spring-forward boundary
        # (shared with the service-level twin of this test).
        assert expected_days_left in PLUS_THREE_DAY_LOCAL_DATE_SHIFTS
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

        # Dashboard devices endpoint immediately reflects the synced date
        # (-1 day -> overdue; 0 days across a DST boundary -> due today)
        after_devices = lan_client.get("/api/dashboard/devices").json()
        assert len(after_devices) == 1
        assert after_devices[0]["calibration_days_left"] == expected_days_left
        assert after_devices[0]["calibration_state"] == (
            "overdue" if expected_days_left < 0 else "due"
        )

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
        """A weekend power-off catch-up drains once a fast PC is followed by a truthful one.

        Review finding `time_sync.py:227`: `fake-hwclock` restores the time
        saved at shutdown, so the catch-up baseline is behind real time by the
        whole power-off duration (not "up to an hour"). A truthful catch-up then
        lands far above `baseline + 5 s` and never retires, which leaves the LAN
        floor at the pre-power-off snapshot and lets rows written since boot be
        backdated over until a restart.

        This is the one arrival order that closes that window before a backdate
        (ADR 0008): the fast PC re-anchors the baseline, then the truthful
        rewind lands at or below it and retires the chain. Forward-only and
        dead-band-only polling do not, which the `..._window_...` tests pin.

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

    def test_post_power_off_window_small_rewind_first_then_backdate_is_accepted(
        self, lan_client, client, db_session, monkeypatch
    ):
        """Order 1: a slow PC re-anchors, and the *next* rewind (the backdate) is what retires.

        Pins the exact behaviour ADR 0008 Consequences describe. A re-anchor
        moves only the retirement baseline; the LAN floor stays at the
        pre-power-off snapshot until a rewind lands at or below the new
        baseline, and that rewind can be the backdate itself. So the
        yesterday-dated phone is accepted here, and it is its own rewind that
        retires the chain.
        """
        _pretend_just_booted(monkeypatch)
        friday_floor = self._catch_up_after_a_60h_power_off(
            lan_client, client, db_session
        )

        # A PC 2 min slow: a rewind, re-anchored, chain still open.
        slow = _synced_ok(lan_client, int((time.time() - 120) * 1000))
        assert slow["drift_seconds"] < 0
        assert get_lan_forward_floor_epoch() == friday_floor
        assert get_lan_forward_anchor_clock() == pytest.approx(
            time.time() - 120, abs=30
        )

        # The backdate is accepted, and now lands below the re-anchored
        # baseline, so it also retires the chain.
        backdate = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert backdate.status_code == 200
        assert backdate.json()["synced"] is True
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=120.0)
        assert get_lan_forward_floor_epoch() is None

    def test_post_power_off_window_forward_only_polls_then_backdate_is_accepted(
        self, lan_client, client, db_session, monkeypatch
    ):
        """Order 2: forward-only corrections never retire the chain, so the backdate is accepted.

        One fast PC, or a Pi whose crystal runs slow against the PCs, produces
        only forward corrections. Each one re-anchors, none of them rewinds, so
        the chain stays open until the service restarts and the backdate is
        accepted. This is the arrival order the residual is really about.
        """
        _pretend_just_booted(monkeypatch)
        friday_floor = self._catch_up_after_a_60h_power_off(
            lan_client, client, db_session
        )

        cursor = int((time.time() + 120) * 1000)
        for _ in range(3):
            forward = _synced_ok(lan_client, cursor)
            assert forward["drift_seconds"] > 5.0
            assert get_lan_forward_floor_epoch() == friday_floor
            # Re-anchored on every poll: the baseline follows the new clock.
            assert get_lan_forward_anchor_clock() == pytest.approx(
                cursor / 1000.0, abs=2.0
            )
            # 10 min of browser time between polls, as if the Pi clock lagged.
            cursor += 10 * 60 * 1000
        assert get_lan_forward_floor_epoch() == friday_floor

        backdate = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert backdate.status_code == 200
        assert backdate.json()["synced"] is True
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=3 * 3600.0)

    def test_post_power_off_window_truthful_only_polls_then_backdate_is_accepted(
        self, lan_client, client, db_session, monkeypatch
    ):
        """Order 3: dead-band polls are no-ops, so the backdate is accepted and the chain stays open.

        A site whose only dashboards are truthful never re-anchors at all: once
        the catch-up is applied, every later poll is inside the ±5 s dead band,
        which returns ``synced: false`` before the baseline code runs. The
        backdate then neither re-anchors nor retires the chain, so absent a
        later rewind at or below the baseline the window lasts until the
        service restarts.
        """
        _pretend_just_booted(monkeypatch)
        friday_floor = self._catch_up_after_a_60h_power_off(
            lan_client, client, db_session
        )
        anchor = get_lan_forward_anchor_clock()
        assert anchor is not None

        for _ in range(3):
            dead_band = lan_client.post(
                "/api/system/time-sync", json={"epoch_ms": _truthful_ms()}
            )
            assert dead_band.status_code == 200
            assert dead_band.json()["synced"] is False
            assert dead_band.json()["method"] == "none"
            assert get_lan_forward_anchor_clock() == anchor
            assert get_lan_forward_floor_epoch() == friday_floor

        backdate = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert backdate.status_code == 200
        assert backdate.json()["synced"] is True
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=120.0)
        # Still open: the stale baseline is far below the backdated clock, so
        # even that rewind did not retire it.
        assert get_lan_forward_floor_epoch() == friday_floor

        # A second, deeper backdate (2 days) is accepted too: still above the
        # pre-power-off snapshot.
        deeper = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 48 * 3600) * 1000)},
        )
        assert deeper.status_code == 200
        assert deeper.json()["synced"] is True
        assert get_time_offset_seconds() == pytest.approx(-48 * 3600.0, abs=120.0)

    def test_post_power_off_window_fast_then_truthful_refuses_the_backdate(
        self, lan_client, client, db_session, monkeypatch
    ):
        """Order 4: a fast PC followed by a truthful one retires the chain, so the backdate is 403.

        The only arrival order that closes the window before the backdate: the
        truthful correction lands at or below the re-anchored baseline.
        """
        _pretend_just_booted(monkeypatch)
        self._catch_up_after_a_60h_power_off(lan_client, client, db_session)

        assert _synced_ok(lan_client, int((time.time() + 120) * 1000))
        assert get_lan_forward_floor_epoch() is not None
        truthful = _synced_ok(lan_client, _truthful_ms())
        assert truthful["drift_seconds"] == pytest.approx(-120.0, abs=15.0)
        assert get_lan_forward_floor_epoch() is None

        refused = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert refused.status_code == 403
        assert "newest protected transaction" in refused.json()["detail"]
        assert abs(get_time_offset_seconds()) < 5.0

    def test_accepted_backdate_is_not_transient_until_a_restart(
        self, lan_client, client, db_session, monkeypatch
    ):
        """A backdate plus the next truthful poll does NOT re-arm the live floor; only a restart does.

        Review finding at ``time_sync.py:314``: "the accepted backdate is
        transient, the live floor re-arms" was wrong. The clock comes back, but
        the truthful poll is a **forward** jump, so ``_record_forward_jump_floor``
        snapshots with a cutoff of the backdated clock plus the dead band. Every
        row written since boot is newer than that clock, so the snapshot reverts
        to the pre-power-off row and a second backdate is accepted. The loop
        repeats until the service restarts while the clock is back at real time
        — a fresh process has no chain, so the floor is read live at the real
        clock.
        """
        _pretend_just_booted(monkeypatch)
        friday_floor = self._catch_up_after_a_60h_power_off(
            lan_client, client, db_session
        )
        monday = TransactionRepository.get_newest_timestamp(db_session)

        # Order 1: a slow PC re-anchors, then the backdate retires the chain.
        assert _synced_ok(lan_client, int((time.time() - 120) * 1000))
        backdate = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert backdate.status_code == 200
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=120.0)
        assert get_lan_forward_floor_epoch() is None

        # The next truthful poll restores the clock but opens a *new* chain
        # whose floor is the pre-power-off row again: the Monday borrow is not
        # protected by it.
        truthful = _synced_ok(lan_client, _truthful_ms())
        assert truthful["drift_seconds"] == pytest.approx(24 * 3600.0, abs=600.0)
        assert abs(get_time_offset_seconds()) < 5.0
        reopened_floor = get_lan_forward_floor_epoch()
        assert reopened_floor is not None
        assert reopened_floor == pytest.approx(friday_floor, abs=5.0)
        assert monday is not None
        assert reopened_floor < _epoch_utc(monday) - 3600

        # So a second backdate is accepted as well, and the third round trip
        # keeps working: the exposure does not heal itself.
        second = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert second.status_code == 200
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=120.0)
        assert _synced_ok(lan_client, _truthful_ms())
        third = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert third.status_code == 200
        assert get_time_offset_seconds() == pytest.approx(-24 * 3600.0, abs=120.0)

        # The documented recovery: restart the service once the clock is back
        # at real time. The fresh process has no chain, so the live floor is the
        # Monday borrow and the backdate is refused.
        assert _synced_ok(lan_client, _truthful_ms())
        reset_time_offset()
        assert get_lan_forward_floor_epoch() is None
        after_restart = lan_client.post(
            "/api/system/time-sync",
            json={"epoch_ms": int((time.time() - 24 * 3600) * 1000)},
        )
        assert after_restart.status_code == 403
        assert "newest protected transaction" in after_restart.json()["detail"]
        assert abs(get_time_offset_seconds()) < 5.0

    def test_boot_window_bad_push_is_never_adopted_as_the_live_floor(
        self, lan_client, client, db_session, monkeypatch
    ):
        """A bad push inside the boot window must not become the floor, which is why no poll raises it.

        Review finding at time_sync.py:321 suggests raising the floor to
        `max(floor, newest row at or before post_sync + 5)` or retiring the
        chain on an eligible re-anchor, and counting a dead-band poll as
        confirmation. On this boot path that is unsafe: a +10 day push is
        indistinguishable from a genuine catch-up, so the bad browser's own
        next poll carries `post_sync = +10 d`, and the newest row at or before
        it is the row its tap mis-stamped. Adopting that as the floor (or
        retiring, which reads the same live floor) refuses every truthful
        correction afterwards — the permanent pin the earlier review rounds
        closed. The row is therefore kept out of the floor, and the accepted
        backdate stays in the separate, documented residual instead.
        """
        _pretend_just_booted(monkeypatch)
        _seed_past_transaction(db_session)
        assert _synced_ok(client, int((time.time() - 60 * 3600) * 1000))[
            "method"
        ] == "memory_offset"

        bad_ms = int((time.time() + 10 * 86400) * 1000)
        assert _synced_ok(lan_client, bad_ms)
        poison = _seed_jumped_transaction(db_session, "POISON", slot=8)
        assert poison.timestamp > datetime.now(timezone.utc) + timedelta(days=9)

        # The bad browser's own next poll: inside the dead band, so it is a
        # no-op today. `post_sync` here is the jumped +10 d clock.
        repeat = lan_client.post(
            "/api/system/time-sync", json={"epoch_ms": bad_ms + 3_000}
        )
        assert repeat.status_code == 200
        assert repeat.json()["synced"] is False
        assert get_lan_forward_floor_epoch() != _epoch_utc(poison.timestamp)

        # This is the floor the rejected rule would have adopted here.
        proposed = TransactionRepository.get_newest_timestamp(
            db_session, not_after=time.time() + 10 * 86400 + 8
        )
        assert proposed is not None
        assert _epoch_utc(proposed) == _epoch_utc(poison.timestamp)
        assert time.time() < _epoch_utc(proposed) - 5, (
            "a raised floor would have refused a truthful browser"
        )

        # A truthful correction still recovers, and the poison row is not the floor.
        recovered = _synced_ok(lan_client, _truthful_ms())
        assert recovered["drift_seconds"] < 0
        assert abs(get_time_offset_seconds()) < 5.0
        assert get_lan_forward_floor_epoch() != _epoch_utc(poison.timestamp)

    @staticmethod
    def _catch_up_after_a_60h_power_off(lan_client, client, db_session) -> float:
        """Seed a Friday row, boot 60 h stale, catch up truthfully, then borrow Monday.

        Returns:
            float: The pre-power-off snapshot the catch-up left as the LAN floor.
        """
        _seed_past_transaction(db_session, minutes_ago=60 * 60)
        assert _synced_ok(client, int((time.time() - 60 * 3600) * 1000))[
            "method"
        ] == "memory_offset"
        assert _synced_ok(lan_client, _truthful_ms())
        friday_floor = get_lan_forward_floor_epoch()
        assert friday_floor is not None
        # A kiosk borrow stamped since boot, i.e. *after* the Friday snapshot.
        monday_txn = _seed_jumped_transaction(db_session, "MONDAY", slot=9)
        assert monday_txn.timestamp > datetime.now(timezone.utc) - timedelta(minutes=5)
        return friday_floor

    def test_post_power_off_forward_jump_never_blocks_a_truthful_sync(
        self, lan_client, client, db_session
    ):
        """A stale post-power-off clock (simulated via loopback) still syncs forward, and later truthful LAN syncs pass.

        After a power-off `fake-hwclock` restores the clock saved at shutdown, so
        the first *truthful* jump is forward. The snapshot taken then is
        anchored to the stale clock, and it only retires once a rewind lands at
        or below the re-anchored baseline (ADR 0008 residual); it must never
        refuse a truthful browser.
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

