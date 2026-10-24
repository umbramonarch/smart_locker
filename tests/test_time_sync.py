"""
File: test_time_sync.py
Description: Unit and service tests for offline Raspberry Pi browser clock
             synchronization (smart_locker.services.time_sync), calibration
             date propagation, TransactionLog UTC default propagation, and
             deploy sudoers rules.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_time_sync.py -v
"""

import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from smart_locker.database.models import DeviceStatus
from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.domain.dates import set_utc_clock, utc_now
from smart_locker.services.calibration import (
    calibration_fields,
    calibration_info,
    calibration_snapshot,
    calibration_state,
    days_left,
)
from smart_locker.services.time_sync import (
    DRIFT_THRESHOLD_SECONDS,
    LAN_REANCHOR_MAX_SKEW_SECONDS,
    MAX_VALID_EPOCH_MS,
    MIN_VALID_EPOCH_MS,
    clear_lan_forward_floor,
    get_lan_forward_anchor_clock,
    get_lan_forward_floor_epoch,
    get_time_offset_seconds,
    lan_forward_floor_honest_now,
    maybe_reanchor_lan_forward_floor,
    note_lan_forward_jump,
    now_utc,
    reset_time_offset,
    should_retire_lan_forward_floor,
    sync_time_from_client,
    today_local,
)
from smart_locker.sync import location_writeback, sync_status

REPO_ROOT = Path(__file__).resolve().parent.parent

# Calendar-day shift the local date takes from a +3 day *UTC* drift: -1 normally,
# 0 across a fall-back (the offset shrinks, so +72 h lands earlier in the day),
# and -2 across a spring-forward (the offset grows, so it lands later). Those are
# the only three possibilities: the local day advances by three days plus
# floor((local hour + offset delta) / 24), and a real offset delta is under a
# day. Shared with tests/api/test_system_routes.py, which runs the same +3 day
# scenario through the route, and checked against instant arithmetic by
# test_plus_three_days_drift_dst_shift_range_is_complete.
PLUS_THREE_DAY_LOCAL_DATE_SHIFTS = (-2, -1, 0)


def _plus_three_day_shift(base_local: datetime, later_offset_hours: float) -> int:
    """Days from the +3 day local date to a due date set two days after ``base_local``.

    Models what ``test_plus_three_days_drift_updates_today_calibration_and_models``
    derives at run time, but from a fixed instant and offset so a DST boundary
    can be exercised on any host.

    Args:
        base_local: Local wall-clock instant the sync starts from.
        later_offset_hours: UTC offset in force three days later.

    Returns:
        int: ``(base_local date + 2 days) - (base_local + 72 h UTC, local date)``.
    """
    base_utc = (base_local - base_local.utcoffset()).replace(tzinfo=timezone.utc)
    later_local = (base_utc + timedelta(days=3)).astimezone(
        timezone(timedelta(hours=later_offset_hours))
    )
    return (base_local.date() + timedelta(days=2) - later_local.date()).days


class TestTimeSyncService:
    """Unit tests for sync_time_from_client, now_utc, and today_local."""

    def test_plus_three_days_drift_updates_today_calibration_and_models(
        self, db_session
    ):
        """A +3 day client drift updates today_local, calibration_info, and TransactionLog.timestamp.

        The drift is three days of *UTC*, so the shifted local date is derived
        from the same instant arithmetic the service uses rather than assuming
        "three UTC days == three local dates": a DST change inside the window
        moves the local calendar date by two days (offset grows) or four days
        (offset shrinks) instead of three, and the hardcoded -1 used to fail
        twice a year.
        """
        base_utc = datetime.now(timezone.utc)
        base_today = base_utc.astimezone().date()
        due_in_two_days = base_today + timedelta(days=2)
        expected_today = (base_utc + timedelta(days=3)).astimezone().date()
        expected_days_left = (due_in_two_days - expected_today).days
        # -1 normally; 0 across a fall-back, -2 across a spring-forward boundary.
        assert expected_days_left in PLUS_THREE_DAY_LOCAL_DATE_SHIFTS

        # Before sync: due in 2 days -> due_soon (+2 days left)
        before_cal = calibration_info(due_in_two_days)
        assert before_cal["calibration_days_left"] == 2
        assert before_cal["calibration_state"] == "due_soon"

        # Simulate client clock +3 days ahead of system time
        three_days_ms = int((time.time() + 3 * 86400) * 1000)
        result = sync_time_from_client(three_days_ms)

        assert result["ok"] is True
        assert result["synced"] is True
        assert result["method"] == "memory_offset"
        assert result["drift_seconds"] == pytest.approx(3 * 86400, abs=5.0)
        assert get_time_offset_seconds() == pytest.approx(3 * 86400, abs=5.0)

        # today_local() and now_utc() immediately reflect +3 days
        assert today_local() == expected_today
        assert (now_utc() - base_utc).total_seconds() == pytest.approx(
            3 * 86400, abs=5.0
        )

        # calibration_info(), calibration_fields(), calibration_snapshot(), days_left(), calibration_state()
        after_cal = calibration_info(due_in_two_days)
        assert after_cal["calibration_days_left"] == expected_days_left
        assert after_cal["calibration_state"] == (
            "overdue" if expected_days_left < 0 else "due"
        )
        if expected_days_left < 0:
            assert (
                f"overdue by {-expected_days_left} day(s)"
                in (after_cal["calibration_warning"] or "")
            )
        else:
            assert "due today" in (after_cal["calibration_warning"] or "")
        assert calibration_fields(due_in_two_days) == after_cal
        assert days_left(due_in_two_days) == expected_days_left
        assert calibration_state(due_in_two_days) == after_cal["calibration_state"]
        snap_today, _ = calibration_snapshot()
        assert snap_today == expected_today

        # TransactionLog.timestamp default (via models._utcnow -> domain.dates.utc_now) reflects +3 days
        user = UserRepository.create(
            db_session,
            display_name="Clock Tester",
            uid_hmac="clock-hmac-1",
            encrypted_card_uid="enc-1",
        )
        device = DeviceRepository.create(
            db_session,
            name="Fluke 87V",
            device_type="Multimeter",
            pm_number="PM-CLK-1",
            locker_slot=1,
            calibration_due=due_in_two_days,
        )
        DeviceRepository.borrow(db_session, device, user.id)
        tx = TransactionRepository.log_borrow(
            db_session, user_id=user.id, device_id=device.id
        )
        db_session.commit()

        assert tx.timestamp is not None
        tx_utc = (
            tx.timestamp
            if tx.timestamp.tzinfo is not None
            else tx.timestamp.replace(tzinfo=timezone.utc)
        )
        assert (tx_utc - base_utc).total_seconds() == pytest.approx(
            3 * 86400, abs=10.0
        )

    def test_plus_three_days_drift_dst_shift_range_is_complete(self):
        """The +3 day drift shifts the local date by 3 days, or by 2/4 across a DST change — never more.

        Review finding at ``tests/test_time_sync.py:76``: the guard on the test
        above allowed only ``(-1, 0)``, which is the autumn direction. Going the
        other way the local offset grows, so +72 h of UTC can land a calendar
        day later still (``-2``). This pins the complete range with fixed
        offsets, so it does not depend on the runner's local zone or tzdata.
        """
        cet = timezone(timedelta(hours=1))
        cest = timezone(timedelta(hours=2))

        # Spring forward: offset grows by an hour, so Thu 23:30 + 72 h UTC is
        # Mon 00:30 and a Saturday due date is two days overdue (-2).
        spring = datetime(2027, 3, 25, 23, 30, tzinfo=cet)
        assert _plus_three_day_shift(spring, 2) == -2
        assert _plus_three_day_shift(spring, 1) == -1

        # Autumn fall-back at the same local hour keeps the third day (-1).
        autumn = datetime(2026, 10, 22, 23, 30, tzinfo=cest)
        assert _plus_three_day_shift(autumn, 1) == -1

        # Fall-back just after local midnight pushes the +3 day into a later
        # calendar date, so a due date two days out is exactly today (0).
        autumn_midnight = datetime(2026, 10, 23, 0, 30, tzinfo=cest)
        assert _plus_three_day_shift(autumn_midnight, 1) == 0

        # Outside a change the shift is exactly three days (-1).
        plain = datetime(2026, 11, 11, 23, 30, tzinfo=cet)
        assert _plus_three_day_shift(plain, 1) == -1

        # The shared guard must accept exactly the three values the arithmetic
        # can produce; anything outside it means the instant arithmetic drifted,
        # and anything missing would flake the two tests that use it.
        assert {
            _plus_three_day_shift(spring, 2),
            _plus_three_day_shift(spring, 1),
            _plus_three_day_shift(autumn_midnight, 1),
            _plus_three_day_shift(autumn, 1),
        } == set(PLUS_THREE_DAY_LOCAL_DATE_SHIFTS)

    def test_sync_status_and_writeback_use_synced_clock(self):
        """sync_status and location_writeback timestamps follow the synced clock."""
        three_days_ms = int((time.time() + 3 * 86400) * 1000)
        sync_time_from_client(three_days_ms)
        expected_date = (datetime.now(timezone.utc) + timedelta(days=3)).date()

        sync_status.record_error("manual", "test error")
        snap = sync_status.get()
        assert snap["at"] is not None
        assert datetime.fromisoformat(snap["at"]).date() == expected_date
        assert snap["ago"] == "just now"

        wb_res = location_writeback.WritebackResult(written=1, saved=True)
        location_writeback._remember_writeback(wb_res)
        last_wb = location_writeback.last_writeback()
        assert last_wb is not None
        assert datetime.fromisoformat(last_wb["at"]).date() == expected_date

    @pytest.mark.parametrize(
        "bad_epoch_ms",
        [
            MIN_VALID_EPOCH_MS - 1,  # 2024-12-31T23:59:59.999Z
            0,
            -1_000_000,
            MAX_VALID_EPOCH_MS + 1,  # 2100-01-01T00:00:00.001Z
            9_999_999_999_999,
            True,
            False,
            "1750000000000",
            1750000000000.5,
            None,
        ],
    )
    def test_sanity_bounds_reject_invalid_timestamps(self, bad_epoch_ms):
        """Pre-2025, post-2100, boolean, float, string, or None timestamps raise ValueError."""
        with pytest.raises(ValueError, match="epoch_ms"):
            sync_time_from_client(bad_epoch_ms)  # type: ignore[arg-type]
        assert get_time_offset_seconds() == 0.0

    @pytest.mark.parametrize("delta_sec", [0.0, 1.5, -2.5, 4.9, -4.9])
    def test_small_drift_within_threshold_does_not_sync_or_call_sudo(
        self, monkeypatch, delta_sec
    ):
        """Drifts within ±5 seconds return synced=False and never invoke subprocess.run."""
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "smart_locker.services.time_sync.subprocess.run", fake_run
        )

        client_ms = int((time.time() + delta_sec) * 1000)
        result = sync_time_from_client(client_ms)

        assert result["ok"] is True
        assert result["synced"] is False
        assert result["method"] == "none"
        assert abs(result["drift_seconds"]) <= DRIFT_THRESHOLD_SECONDS
        assert get_time_offset_seconds() == 0.0
        assert calls == []

    def test_second_sync_with_same_drifted_clock_is_noop(self):
        """A repeat sync at the same client time is not re-applied (no sudo here, so no false sync)."""
        target_ms = int((time.time() + 86400) * 1000)
        first = sync_time_from_client(target_ms)
        assert first["synced"] is True
        assert first["method"] == "memory_offset"

        # The OS clock retry is attempted, but _try_set_system_clock refuses to
        # touch the kernel clock under pytest, so nothing new is reported.
        second = sync_time_from_client(target_ms)
        assert second["ok"] is True
        assert second["synced"] is False
        assert second["method"] == "none"
        assert abs(second["drift_seconds"]) <= DRIFT_THRESHOLD_SECONDS
        assert get_time_offset_seconds() == pytest.approx(86400.0, abs=5.0)

    def test_system_clock_sudo_date_success_resets_memory_offset(
        self, monkeypatch
    ):
        """When sudo /usr/bin/date succeeds on the Pi, method is system_clock and offset resets to 0.0."""
        calls: list[tuple[list[str], dict]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "smart_locker.services.time_sync.subprocess.run", fake_run
        )

        # Pre-seed a non-zero fallback offset to prove sudo success clears it
        sync_time_from_client(int((time.time() + 1000) * 1000))

        calls.clear()
        reset_time_offset()
        target_sec = int(time.time()) + 7200
        result = sync_time_from_client(target_sec * 1000)

        assert result["ok"] is True
        assert result["synced"] is True
        assert result["method"] == "system_clock"
        assert get_time_offset_seconds() == 0.0
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        assert cmd == [
            "sudo",
            "-n",
            "/usr/bin/date",
            "-u",
            "-s",
            f"@{target_sec}",
        ]
        assert kwargs["timeout"] == 3
        assert kwargs["check"] is False
        assert kwargs["capture_output"] is True

    @pytest.mark.parametrize(
        "failure",
        [
            "nonzero",
            "timeout",
            "oserror",
        ],
    )
    def test_system_clock_failure_falls_back_to_memory_offset(
        self, monkeypatch, failure
    ):
        """Non-zero exit, TimeoutExpired, or OSError from sudo date falls back to memory_offset."""

        def fake_run(cmd, **kwargs):
            if failure == "nonzero":
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="sudo: a password is required"
                )
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)
            raise OSError("sudo not found")

        monkeypatch.setattr(
            "smart_locker.services.time_sync.subprocess.run", fake_run
        )

        target_ms = int((time.time() + 3600) * 1000)
        result = sync_time_from_client(target_ms)

        assert result["ok"] is True
        assert result["synced"] is True
        assert result["method"] == "memory_offset"
        assert get_time_offset_seconds() == pytest.approx(3600.0, abs=5.0)

    def test_failed_sudo_then_recovered_retries_os_clock_and_clears_offset(
        self, monkeypatch
    ):
        """A fallback offset is never permanent: the next sync retries sudo date and resets the offset."""
        calls: list[list[str]] = []
        state = {"failing": True}

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if state["failing"]:
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="sudo: a password is required"
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "smart_locker.services.time_sync.subprocess.run", fake_run
        )

        target_sec = int(time.time()) + 3600
        target_ms = target_sec * 1000

        # The sudoers drop-in is not applied yet -> in-memory offset fallback.
        first = sync_time_from_client(target_ms)
        assert first["synced"] is True
        assert first["method"] == "memory_offset"
        assert get_time_offset_seconds() == pytest.approx(3600.0, abs=5.0)
        assert len(calls) == 1

        # Operator applies the sudoers drop-in; the next 15-minute dashboard
        # poll is inside the ±5 s dead band against the offset-corrected clock,
        # yet the OS (kernel) clock is still an hour stale and must be retried.
        state["failing"] = False
        calls.clear()
        second = sync_time_from_client(target_ms)

        assert second["ok"] is True
        assert second["synced"] is True
        assert second["method"] == "system_clock"
        assert second["drift_seconds"] == pytest.approx(3600.0, abs=5.0)
        assert get_time_offset_seconds() == 0.0
        assert calls == [
            ["sudo", "-n", "/usr/bin/date", "-u", "-s", f"@{target_sec}"]
        ]

    def test_failed_sudo_retry_keeps_offset_and_reports_not_synced(
        self, monkeypatch
    ):
        """When the OS clock retry also fails, the offset stays and synced stays False (no SSE loop)."""

        def fake_run(cmd, **_kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)

        monkeypatch.setattr(
            "smart_locker.services.time_sync.subprocess.run", fake_run
        )

        target_ms = int((time.time() + 600) * 1000)
        assert sync_time_from_client(target_ms)["method"] == "memory_offset"
        offset_before = get_time_offset_seconds()
        assert offset_before == pytest.approx(600.0, abs=5.0)

        second = sync_time_from_client(target_ms)

        assert second["ok"] is True
        assert second["synced"] is False
        assert second["method"] == "none"
        assert abs(second["drift_seconds"]) <= DRIFT_THRESHOLD_SECONDS
        assert get_time_offset_seconds() == pytest.approx(offset_before, abs=0.5)

    def test_domain_utc_now_fallback_when_clock_cleared(self):
        """domain.dates.utc_now falls back to datetime.now(timezone.utc) if hook is None."""
        try:
            set_utc_clock(None)
            dt = utc_now()
            assert dt.tzinfo == timezone.utc
            assert abs((dt - datetime.now(timezone.utc)).total_seconds()) < 2.0
        finally:
            set_utc_clock(now_utc)


class TestLanForwardFloorAnchor:
    """Unit tests for the forward-jump floor, its anchor, and its retirement rule."""

    def test_reset_clears_floor_and_anchor(self):
        """reset_time_offset clears the floor, the baseline clock, and the monotonic anchor."""
        note_lan_forward_jump(1000.0)
        assert get_lan_forward_floor_epoch() == 1000.0
        assert get_lan_forward_anchor_clock() is not None
        assert lan_forward_floor_honest_now() is not None

        reset_time_offset()

        assert get_lan_forward_floor_epoch() is None
        assert get_lan_forward_anchor_clock() is None
        assert lan_forward_floor_honest_now() is None

    def test_first_jump_of_a_chain_wins(self, monkeypatch):
        """A second forward jump cannot raise the floor or move the baseline."""
        note_lan_forward_jump(1000.0)
        baseline = get_lan_forward_anchor_clock()
        note_lan_forward_jump(9_000_000_000.0)

        assert get_lan_forward_floor_epoch() == 1000.0
        assert get_lan_forward_anchor_clock() == baseline

    def test_honest_now_advances_without_the_wall_clock(self, monkeypatch):
        """The honest estimate follows the monotonic clock, not the (jumped) wall clock."""
        now = 1000.0
        mono = 50.0
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: now)
        monkeypatch.setattr(
            "smart_locker.services.time_sync.time.monotonic", lambda: mono
        )

        note_lan_forward_jump(900.0)
        assert lan_forward_floor_honest_now() == pytest.approx(1000.0)

        # Real time moves on; the estimate must advance even if the wall clock is
        # stuck in a jumped future.
        now = 9_000_000_000.0
        mono = 80.0
        assert lan_forward_floor_honest_now() == pytest.approx(1030.0)

    def test_partial_rewind_is_not_retirable(self, monkeypatch):
        """A clock still years in the future must not retire the snapshot."""
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: 1000.0)
        monkeypatch.setattr("smart_locker.services.time_sync.time.monotonic", lambda: 0.0)
        note_lan_forward_jump(1000.0)

        # Post-sync clock 2098 vs an unjumped clock of ~1000.
        huge = 4_000_000_000.0
        assert should_retire_lan_forward_floor(huge) is False

    def test_genuine_correction_is_retirable(self, monkeypatch):
        """A clock back at (or below) the unjumped estimate retires the snapshot."""
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: 1000.0)
        monkeypatch.setattr("smart_locker.services.time_sync.time.monotonic", lambda: 0.0)
        note_lan_forward_jump(1000.0)

        assert should_retire_lan_forward_floor(1000.0) is True
        assert should_retire_lan_forward_floor(800.0) is True
        # Just past the dead band is no longer "back to normal".
        assert should_retire_lan_forward_floor(
            1000.0 + 2 * DRIFT_THRESHOLD_SECONDS
        ) is False

    def test_no_chain_has_nothing_to_retire(self):
        """Without an outstanding chain the cleanup is a no-op."""
        assert should_retire_lan_forward_floor(1.0) is False
        clear_lan_forward_floor()
        assert get_lan_forward_floor_epoch() is None

    def test_clear_drops_floor_and_anchor_together(self):
        """Clearing the floor also drops the baseline so a later jump re-anchors."""
        note_lan_forward_jump(1000.0)
        clear_lan_forward_floor()

        assert get_lan_forward_floor_epoch() is None
        assert get_lan_forward_anchor_clock() is None
        assert lan_forward_floor_honest_now() is None

        note_lan_forward_jump(2000.0)
        assert get_lan_forward_floor_epoch() == 2000.0

    def test_small_skew_reanchors_a_plausible_catch_up(self, monkeypatch):
        """A small correction after a post-power-off catch-up moves the baseline forward."""
        # The Pi was off for 60 h: the clock reads the shutdown time, so the
        # catch-up baseline is 60 h behind the client.
        shutdown_clock = 1_000_000.0
        monkeypatch.setattr(
            "smart_locker.services.time_sync.time.time", lambda: shutdown_clock
        )
        monkeypatch.setattr("smart_locker.services.time_sync.time.monotonic", lambda: 0.0)
        note_lan_forward_jump(shutdown_clock)
        assert get_lan_forward_anchor_clock() == pytest.approx(shutdown_clock)

        # A client 90 s slow reports near real time (shutdown + 60 h).
        real_time = shutdown_clock + 60 * 3600.0
        monkeypatch.setattr(
            "smart_locker.services.time_sync.time.monotonic", lambda: 0.0
        )
        assert maybe_reanchor_lan_forward_floor(real_time - 90.0, -90.0) is True
        assert get_lan_forward_anchor_clock() == pytest.approx(real_time - 90.0)
        # The floor is untouched: only the retirement baseline moved.
        assert get_lan_forward_floor_epoch() == pytest.approx(shutdown_clock)
        # And the chain can now be retired by a genuine correction.
        assert should_retire_lan_forward_floor(real_time - 95.0) is True

    def test_large_skew_does_not_reanchor(self, monkeypatch):
        """An hour and beyond is a push, not browser skew, so the baseline stays."""
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: 1000.0)
        monkeypatch.setattr("smart_locker.services.time_sync.time.monotonic", lambda: 0.0)
        note_lan_forward_jump(1000.0)
        anchor = get_lan_forward_anchor_clock()

        assert (
            maybe_reanchor_lan_forward_floor(
                1000.0 + LAN_REANCHOR_MAX_SKEW_SECONDS + 1, 50_000.0
            )
            is False
        )
        assert get_lan_forward_anchor_clock() == anchor

    def test_far_future_chain_is_not_reanchorable(self, monkeypatch):
        """A clock decades past its baseline is a bad push, so no re-anchor (anti-walk-down)."""
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: 1000.0)
        monkeypatch.setattr("smart_locker.services.time_sync.time.monotonic", lambda: 0.0)
        note_lan_forward_jump(1000.0)
        anchor = get_lan_forward_anchor_clock()

        # 2099-vs-2026, stepping down an hour at a time: still far outside the
        # plausible catch-up window, so nothing re-anchors.
        far_future = 4_000_000_000.0
        assert maybe_reanchor_lan_forward_floor(far_future, -3600.0) is False
        assert maybe_reanchor_lan_forward_floor(far_future - 3600.0, -3600.0) is False
        assert get_lan_forward_anchor_clock() == anchor

    def test_late_chain_is_not_reanchorable(self, monkeypatch):
        """A chain opened long after boot is a bad push, so small skew never re-anchors it."""
        monkeypatch.setattr("smart_locker.services.time_sync.time.time", lambda: 1000.0)
        monkeypatch.setattr(
            "smart_locker.services.time_sync.time.monotonic", lambda: 7 * 86400.0
        )
        note_lan_forward_jump(1000.0)
        anchor = get_lan_forward_anchor_clock()

        # Well inside the outage window and well inside the skew cap, so the
        # boot window is the only thing refusing it.
        assert maybe_reanchor_lan_forward_floor(1000.0 + 3600.0, 3600.0) is False
        assert get_lan_forward_anchor_clock() == anchor

    def test_no_reanchor_without_a_chain(self):
        """With no outstanding chain there is no baseline to move."""
        assert maybe_reanchor_lan_forward_floor(1000.0, 10.0) is False
        assert get_lan_forward_anchor_clock() is None


class TestDeploySudoersClockSync:
    """Verify sudoers template and apply-sudoers.sh grant /usr/bin/date -u -s @[0-9]* with LF endings."""

    def test_sudoers_template_grants_date_epoch_rule_and_uses_lf(self):
        """deploy/install/sudoers-smart-locker includes the restricted date rule and has LF endings."""
        path = REPO_ROOT / "deploy" / "install" / "sudoers-smart-locker"
        raw = path.read_bytes()
        assert b"\r\n" not in raw, "sudoers-smart-locker must use LF line endings"
        text = raw.decode("utf-8")
        assert (
            "__APP_USER__ ALL=(root) NOPASSWD: /usr/bin/date -u -s @[0-9]*"
            in text
        )

    def test_apply_sudoers_script_mentions_clock_sync_and_uses_lf(self):
        """deploy/install/apply-sudoers.sh references /usr/bin/date -u -s @[0-9]* and has LF endings."""
        path = REPO_ROOT / "deploy" / "install" / "apply-sudoers.sh"
        raw = path.read_bytes()
        assert b"\r\n" not in raw, "apply-sudoers.sh must use LF line endings"
        text = raw.decode("utf-8")
        assert "/usr/bin/date -u -s @[0-9]*" in text
