"""
File: tests/test_locker_service.py
Description: Unit and contract tests for LockerService per-user borrow limits
             (default 15, dynamically configurable via SMART_LOCKER_MAX_BORROWS),
             calibration warning metadata (Plan 04), tap_router live
             borrowed_count/max_borrows SSE payloads, and the kiosk frontend
             dynamic maxBorrows, calibration warning, and prominent borrow
             confirmation overlay (Plan 05) contracts.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_locker_service.py -v
"""

from datetime import date, timedelta
from pathlib import Path

from smart_locker.auth.session_manager import SessionManager, UserSession
from smart_locker.auth.tap_router import bind_uid_to_device, handle_insert
from smart_locker.database.engine import get_session_factory
from smart_locker.database.models import Device, TransactionType
from smart_locker.database.repositories import (
    DeviceRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.security.hashing import compute_uid_hmac
from smart_locker.services.calibration import (
    borrow_block_reason,
    calibration_fields,
    calibration_info,
    calibration_warning_message,
)
from smart_locker.services.locker_service import (
    BorrowResult,
    LoanOutcome,
    LockerService,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _create_user(db_session, name: str, uid_hmac: str | None = None):
    """Create a test user with a deterministic HMAC."""
    return UserRepository.create(
        db_session,
        display_name=name,
        uid_hmac=uid_hmac or f"hmac-{name}",
        encrypted_card_uid=f"enc-{name}",
        role="user",
    )


def _create_device(
    db_session, index: int, calibration_due: date | None = None
):
    """Create an available test device in slot ``index``."""
    return DeviceRepository.create(
        db_session,
        name=f"Device-{index:02d}",
        device_type="Tool",
        pm_number=f"PM-{index:03d}",
        locker_slot=index,
        calibration_due=calibration_due,
    )


def test_user_can_borrow_up_to_15_devices_and_16th_is_refused(db_session) -> None:
    """Default limit allows borrowing 15 devices and refuses the 16th with (15/15)."""
    user = _create_user(db_session, "Fifteen Borrower")
    devices = [_create_device(db_session, slot) for slot in range(1, 17)]
    db_session.commit()

    user_session = UserSession(user=user, timeout_seconds=120)

    for idx, device in enumerate(devices[:15], start=1):
        outcome = LockerService.borrow_device(db_session, user_session, device.id)
        assert outcome == LoanOutcome(True)
        assert bool(outcome) is True
        assert DeviceRepository.count_borrowed_by_user(db_session, user.id) == idx

    sixteenth = LockerService.borrow_device(db_session, user_session, devices[15].id)
    assert not sixteenth
    assert sixteenth.reason == "borrow limit reached (15/15)"
    assert DeviceRepository.count_borrowed_by_user(db_session, user.id) == 15


def test_monkeypatch_max_borrows_override_respected_for_borrow_and_transfer(
    db_session, monkeypatch
) -> None:
    """SMART_LOCKER_MAX_BORROWS dynamically governs borrow_device, check_transfer, and transfer_device."""
    monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "3")

    user_a = _create_user(db_session, "Receiver User")
    user_b = _create_user(db_session, "Holder User")
    devices = [_create_device(db_session, slot) for slot in range(1, 6)]
    DeviceRepository.borrow(db_session, devices[4], user_b.id)
    db_session.commit()

    session_a = UserSession(user=user_a, timeout_seconds=120)

    for dev in devices[:3]:
        assert LockerService.borrow_device(db_session, session_a, dev.id)

    fourth_borrow = LockerService.borrow_device(db_session, session_a, devices[3].id)
    assert not fourth_borrow
    assert fourth_borrow.reason == "borrow limit reached (3/3)"

    preflight = LockerService.check_transfer(db_session, session_a, devices[4])
    assert not preflight
    assert preflight.reason == "borrow limit reached (3/3)"

    transfer = LockerService.transfer_device(db_session, session_a, devices[4].id)
    assert not transfer
    assert transfer.reason == "borrow limit reached (3/3)"

    monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "4")

    preflight_raised = LockerService.check_transfer(db_session, session_a, devices[4])
    assert preflight_raised
    assert preflight_raised.reason == ""

    transfer_raised = LockerService.transfer_device(
        db_session, session_a, devices[4].id
    )
    assert transfer_raised
    assert DeviceRepository.count_borrowed_by_user(db_session, user_a.id) == 4


def test_tap_router_emits_live_borrowed_count_and_max_borrows(
    db_session, hmac_key, monkeypatch
) -> None:
    """handle_insert includes live borrowed_count and max_borrows on auth_success and device_action."""
    card_uid = "04AA11BB22"
    tag_uid_1 = "04CC33DD44"
    tag_uid_2 = "04EE55FF66"

    user = _create_user(
        db_session,
        "Tap Counter User",
        uid_hmac=compute_uid_hmac(card_uid, hmac_key),
    )
    dev_1 = _create_device(db_session, 1)
    dev_2 = _create_device(db_session, 2)
    bind_uid_to_device(db_session, dev_1, tag_uid_1, hmac_key)
    bind_uid_to_device(db_session, dev_2, tag_uid_2, hmac_key)
    db_session.commit()

    session_mgr = SessionManager(timeout_seconds=120)

    login_res = handle_insert(db_session, card_uid, hmac_key, session_mgr)
    assert login_res.event == "auth_success"
    assert login_res.payload["user"]["id"] == user.id
    assert login_res.payload["borrowed_count"] == 0
    assert login_res.payload["max_borrows"] == 15

    borrow_1 = handle_insert(db_session, tag_uid_1, hmac_key, session_mgr)
    assert borrow_1.event == "device_action"
    assert borrow_1.payload["action"] == "borrow"
    assert borrow_1.payload["borrowed_count"] == 1
    assert borrow_1.payload["max_borrows"] == 15

    borrow_2 = handle_insert(db_session, tag_uid_2, hmac_key, session_mgr)
    assert borrow_2.event == "device_action"
    assert borrow_2.payload["action"] == "borrow"
    assert borrow_2.payload["borrowed_count"] == 2
    assert borrow_2.payload["max_borrows"] == 15

    return_1 = handle_insert(db_session, tag_uid_1, hmac_key, session_mgr)
    assert return_1.event == "device_action"
    assert return_1.payload["action"] == "return"
    assert return_1.payload["borrowed_count"] == 1
    assert return_1.payload["max_borrows"] == 15


def test_kiosk_frontend_uses_dynamic_max_borrows_contract() -> None:
    """Kiosk HTML and JS use dynamic S.maxBorrows (default 15) with no hardcoded / 5 borrowed."""
    index_html = (REPO_ROOT / "smart_locker" / "frontend" / "index.html").read_text(
        encoding="utf-8"
    )
    app_js = (REPO_ROOT / "smart_locker" / "frontend" / "app.js").read_text(
        encoding="utf-8"
    )

    assert "0 / 15 borrowed" in index_html
    assert "0 / 5 borrowed" not in index_html

    assert "maxBorrows: 15" in app_js
    assert "cfg.max_borrows" in app_js
    assert "${n} / ${S.maxBorrows} borrowed" in app_js

    api_borrow_block = app_js.split("async function apiBorrow(")[1].split(
        "async function ", 1
    )[0]
    open_detail_block = app_js.split("function openDetail(")[1].split(
        "function closeDetail(", 1
    )[0]
    update_count_block = app_js.split("async function updateMenuBorrowCount(")[1].split(
        "function setMenuBorrowCount(", 1
    )[0]
    assert "S.maxBorrows" in api_borrow_block
    assert "S.maxBorrows" in open_detail_block
    assert "S.devices.length" in open_detail_block
    assert "Array.isArray(S.devices)" not in open_detail_block
    assert "/ 5 borrowed" not in app_js

    # Concurrent updateMenuBorrowCount calls must coalesce with a trailing fetch
    # (borrowCountDirty loop) rather than returning a stale pre-tap promise.
    assert "borrowCountDirty = true" in update_count_block
    assert "while (borrowCountDirty)" in update_count_block
    assert "if (!borrowCountDirty)" in update_count_block
    assert "if (borrowCountPromise) return borrowCountPromise;" not in update_count_block


def test_calibration_warning_message_and_single_pass_fields() -> None:
    """Calibration warning message, block reason, and fields cover all states."""
    ref = date(2026, 10, 15)
    overdue_due = ref - timedelta(days=10)
    due_today = ref
    due_soon = ref + timedelta(days=5)
    ok_due = ref + timedelta(days=30)

    for candidate in (overdue_due, due_today, due_soon, ok_due, None):
        assert borrow_block_reason(candidate, today=ref) is None

    overdue_warn = (
        f"Warning: Calibration is overdue by 10 day(s) (due {overdue_due.isoformat()})."
    )
    due_warn = f"Warning: Calibration is due today ({due_today.isoformat()})."
    soon_warn = f"Note: Calibration is due in 5 day(s) ({due_soon.isoformat()})."

    assert calibration_warning_message(overdue_due, today=ref) == overdue_warn
    assert calibration_warning_message(due_today, today=ref) == due_warn
    assert calibration_warning_message(due_soon, today=ref) == soon_warn
    assert calibration_warning_message(ok_due, today=ref) is None
    assert calibration_warning_message(None, today=ref) is None

    assert calibration_fields(overdue_due, today=ref) == {
        "calibration_state": "overdue",
        "calibration_days_left": -10,
        "calibration_warning": overdue_warn,
    }
    assert calibration_info(overdue_due, today=ref) == calibration_fields(
        overdue_due, today=ref
    )

    assert calibration_fields(due_today, today=ref) == {
        "calibration_state": "due",
        "calibration_days_left": 0,
        "calibration_warning": due_warn,
    }
    assert calibration_info(due_today, today=ref) == calibration_fields(
        due_today, today=ref
    )

    assert calibration_fields(due_soon, today=ref) == {
        "calibration_state": "due_soon",
        "calibration_days_left": 5,
        "calibration_warning": soon_warn,
    }
    assert calibration_fields(ok_due, today=ref) == {
        "calibration_state": "ok",
        "calibration_days_left": 30,
        "calibration_warning": None,
    }
    assert calibration_fields(None, today=ref) == {
        "calibration_state": None,
        "calibration_days_left": None,
        "calibration_warning": None,
    }


def test_locker_service_borrows_due_and_overdue_devices_with_warning_metadata(
    db_session,
) -> None:
    """LockerService.borrow_device allows due/overdue devices with warning metadata."""
    today = date.today()
    overdue_date = today - timedelta(days=10)

    user = _create_user(db_session, "Calibration Borrower")
    due_dev = _create_device(db_session, 1, calibration_due=today)
    overdue_dev = _create_device(db_session, 2, calibration_due=overdue_date)
    db_session.commit()

    session = UserSession(user=user, timeout_seconds=120)

    due_res = LockerService.borrow_device(db_session, session, due_dev.id)
    expected_due_warn = f"Warning: Calibration is due today ({today.isoformat()})."
    assert due_res.success is True
    assert isinstance(due_res, BorrowResult)
    assert due_res.device is not None
    assert due_res.device.id == due_dev.id
    assert due_res.calibration_state == "due"
    assert due_res.calibration_warning == expected_due_warn
    due_txns = TransactionRepository.get_device_history(db_session, due_dev.id)
    assert len(due_txns) == 1
    assert due_txns[0].notes == expected_due_warn

    overdue_res = LockerService.borrow_device(db_session, session, overdue_dev.id)
    expected_overdue_warn = (
        f"Warning: Calibration is overdue by 10 day(s) (due {overdue_date.isoformat()})."
    )
    assert overdue_res.success is True
    assert isinstance(overdue_res, BorrowResult)
    assert overdue_res.device is not None
    assert overdue_res.device.id == overdue_dev.id
    assert overdue_res.calibration_state == "overdue"
    assert overdue_res.calibration_warning == expected_overdue_warn
    overdue_txns = TransactionRepository.get_device_history(
        db_session, overdue_dev.id
    )
    assert len(overdue_txns) == 1
    assert overdue_txns[0].notes == expected_overdue_warn

    receiver = _create_user(db_session, "Calibration Receiver")
    db_session.commit()
    receiver_session = UserSession(user=receiver, timeout_seconds=120)
    transfer_res = LockerService.transfer_device(
        db_session, receiver_session, overdue_dev.id
    )
    assert transfer_res.success is True
    assert transfer_res.calibration_state == "overdue"
    assert transfer_res.calibration_warning == expected_overdue_warn
    overdue_txns = TransactionRepository.get_device_history(
        db_session, overdue_dev.id
    )
    assert (
        overdue_txns[0].notes
        == f"transferred from Calibration Borrower; {expected_overdue_warn}"
    )

    explicit_dev = _create_device(db_session, 3, calibration_due=overdue_date)
    db_session.commit()
    explicit_borrow = LockerService.borrow_device(
        db_session, session, explicit_dev.id, notes="field run"
    )
    assert explicit_borrow.success is True
    explicit_txns = TransactionRepository.get_device_history(
        db_session, explicit_dev.id
    )
    assert explicit_txns[0].notes == f"field run; {expected_overdue_warn}"

    explicit_transfer = LockerService.transfer_device(
        db_session, receiver_session, explicit_dev.id, notes="handover shift B"
    )
    assert explicit_transfer.success is True
    explicit_txns = TransactionRepository.get_device_history(
        db_session, explicit_dev.id
    )
    assert explicit_txns[0].notes == f"handover shift B; {expected_overdue_warn}"


def test_kiosk_frontend_enables_borrow_with_calibration_warning_contract() -> None:
    """Kiosk JS and CSS allow borrowing due/overdue devices with a warning CTA."""
    app_js = (REPO_ROOT / "smart_locker" / "frontend" / "app.js").read_text(
        encoding="utf-8"
    )
    style_css = (REPO_ROOT / "smart_locker" / "frontend" / "style.css").read_text(
        encoding="utf-8"
    )

    cal_blocked_block = app_js.split("function calBlocked(")[1].split(
        "function ", 1
    )[0]
    assert "return false" in cal_blocked_block
    assert "function calWarningText(" in app_js

    open_detail_block = app_js.split("function openDetail(")[1].split(
        "function closeDetail(", 1
    )[0]
    assert "Calibration Due" not in open_detail_block
    assert "Calibration Overdue" not in open_detail_block
    assert "Confirm Borrow (Calibration Warning)" in open_detail_block
    assert "cal-warn" in open_detail_block

    show_borrow_block = app_js.split("function showBorrowOverlay(")[1].split(
        "function dismissSlotOverlay(", 1
    )[0]
    assert "data.calibration_warning" in show_borrow_block
    assert "handover_requested" not in app_js
    assert "function openHandover(" not in app_js

    assert ".cal-row-overdue" in style_css
    assert ".cal-row-due" in style_css
    assert "#overlay-handover" not in style_css


def test_kiosk_frontend_prominent_borrow_confirmation_overlay_contract() -> None:
    """Kiosk frontend shows the unified full-screen borrow/return slot
    confirmation overlay (Plan 05): badge, PM, calibration warning, 4 s
    auto-dismiss, and lite-mode fast exit."""
    index_html = (REPO_ROOT / "smart_locker" / "frontend" / "index.html").read_text(
        encoding="utf-8"
    )
    style_css = (REPO_ROOT / "smart_locker" / "frontend" / "style.css").read_text(
        encoding="utf-8"
    )
    app_js = (REPO_ROOT / "smart_locker" / "frontend" / "app.js").read_text(
        encoding="utf-8"
    )

    # index.html: the overlay skeleton — action badge, PM badge, calibration
    # warning banner, and the tap-to-continue hint.
    assert 'id="slot-action-badge"' in index_html
    assert 'id="slot-device-pm"' in index_html
    assert 'id="slot-cal-warning"' in index_html
    assert "Tap anywhere to continue" in index_html

    # style.css: badge variants per action, PM badge, and calibration warning
    # states including overdue.
    assert ".slot-action-badge.borrow" in style_css
    assert ".slot-action-badge.return" in style_css
    assert ".slot-device-pm" in style_css
    assert ".slot-cal-warning" in style_css
    assert ".slot-cal-warning.cal-overdue" in style_css

    # app.js: the borrow overlay exists and confirmAction routes successful
    # borrows to it inside the success branch (not a toast).
    assert "function showBorrowOverlay(" in app_js
    confirm_action_block = app_js.split("async function confirmAction(")[1].split(
        "function showToast(", 1
    )[0]
    success_path = confirm_action_block.split("if (result.success) {")[1].split(
        "showToast(", 1
    )[0]
    assert "showBorrowOverlay(" in success_path

    # app.js: SSE device_action borrows open the same full-screen overlay,
    # and refused/failed actions dismiss any open slot overlay before toasting.
    device_action_block = app_js.split(
        "source.addEventListener('device_action'"
    )[1].split("source.addEventListener(", 1)[0]
    assert "data.action === 'borrow'" in device_action_block
    assert "showBorrowOverlay(data)" in device_action_block
    device_action_else_block = device_action_block.split("} else {", 1)[1]
    assert "dismissSlotOverlay()" in device_action_else_block

    # app.js: slot instructions differ per action, in-place re-triggers seed
    # the previous slot before animating to the new slot, and the overlay
    # auto-dismisses after 4 seconds.
    slot_overlay_block = app_js.split("function showSlotOverlay(")[1].split(
        "function showBorrowOverlay(", 1
    )[0]
    assert "'Take from slot'" in slot_overlay_block
    assert "'Put in slot'" in slot_overlay_block
    assert "updateSlotNumber(numEl, prevSlotStr)" in slot_overlay_block
    assert "updateSlotNumber(numEl, slot)" in slot_overlay_block
    assert "setTimeout(dismissSlotOverlay, 4000)" in slot_overlay_block

    # app.js: lite mode shortens the hide animation in dismissSlotOverlay.
    dismiss_slot_block = app_js.split("function dismissSlotOverlay(")[1].split(
        "function ", 1
    )[0]
    assert "PERF.lite ? 200 : 710" in dismiss_slot_block

    # Plan 09: handover overlay removed from index.html; slot overlay hint
    # prompts a logged-in user that a second tap borrows under their name.
    assert 'id="overlay-handover"' not in index_html
    assert "Tap device tag again to borrow under your name" in slot_overlay_block


def test_return_device_allow_other_borrower_records_performed_by(
    db_session,
) -> None:
    """LockerService.return_device refuses non-admin colleague returns by default
    but allows them with allow_other_borrower=True, crediting the original borrower."""
    user_a = _create_user(db_session, "Original Holder")
    user_b = _create_user(db_session, "Colleague Returner")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess_a = SessionManager().start_session(user_a)
    assert LockerService.borrow_device(db_session, sess_a, dev.id).success is True

    sess_b = SessionManager().start_session(user_b)
    ok_default, msg_default = LockerService.return_device(
        db_session, sess_b, dev.id
    )
    assert ok_default is False
    assert "Only the current borrower or an admin" in msg_default

    ok_allowed, msg_allowed = LockerService.return_device(
        db_session, sess_b, dev.id, allow_other_borrower=True
    )
    assert ok_allowed is True
    assert msg_allowed == f"{dev.name} returned."

    txns = TransactionRepository.get_device_history(db_session, dev.id)
    assert len(txns) == 2
    assert txns[0].user_id == user_a.id
    assert txns[0].performed_by_id == user_b.id


def _delete_device_concurrently(device_id: int) -> None:
    """Simulate a dashboard thread deleting device ``device_id`` while a tap waits.

    Uses a second Session on the shared engine so the deletion commits
    outside the tap session's identity map, exactly like USER_STATE_LOCK
    concurrency in production (tap_router loads the Device before the lock).
    """
    other = get_session_factory()()
    try:
        assert DeviceRepository.delete_device(other, device_id) is not None
        other.commit()
    finally:
        other.close()


def _hook_delete_before_service(monkeypatch, method: str, device_id: int) -> None:
    """Commit a concurrent dashboard deletion just before LockerService.<method>.

    ``handle_insert`` runs ``classify_uid`` first, so by the time the hooked
    LockerService method runs, the Device is already loaded into the tap
    session's identity map. Deleting via a second session right there
    reproduces the flagged interleaving: the dashboard delete commits after
    the tag lookup and before the service re-reads under USER_STATE_LOCK.
    """
    original = getattr(LockerService, method)

    def hooked(db_session, *args, **kwargs):
        _delete_device_concurrently(device_id)
        return original(db_session, *args, **kwargs)

    monkeypatch.setattr(LockerService, method, staticmethod(hooked))


def test_idle_tap_of_concurrently_deleted_tag_emits_failed_device_action(
    db_session, hmac_key, monkeypatch
) -> None:
    """Idle borrowed-tag tap survives a concurrent dashboard deletion.

    The device row is deleted after classify_uid loads it into the tap
    session and before return_unattended re-reads under the lock. The tap
    must still return a failed device_action result (never an
    ObjectDeletedError from the expired ORM instance), or the NFC bridge
    drops the tap and the kiosk shows nothing at all.
    """
    holder = _create_user(db_session, "Idle Tag Holder")
    dev = _create_device(db_session, 1)
    tag_uid = "04A2B3C4D5"
    bind_uid_to_device(db_session, dev, tag_uid, hmac_key)
    DeviceRepository.borrow(db_session, dev, holder.id)
    db_session.commit()

    _hook_delete_before_service(monkeypatch, "return_unattended", dev.id)

    result = handle_insert(
        db_session, tag_uid, hmac_key, SessionManager(timeout_seconds=120)
    )

    assert result.event == "device_action"
    assert result.payload["success"] is False
    assert result.payload["action"] == "return"
    assert result.payload["device_id"] == dev.id
    assert result.payload["device_name"] == dev.name
    assert result.payload["pm_number"] == dev.pm_number
    assert result.payload["locker_slot"] == dev.locker_slot
    assert result.cli_message == f"Could not return {dev.name}."


def test_logged_in_tap_of_concurrently_deleted_tag_emits_failed_device_action(
    db_session, hmac_key, monkeypatch
) -> None:
    """Logged-in two-step Return tap survives a concurrent dashboard deletion.

    The first tap of the two-step flow must report the failed return (and
    keep the session open for the next tap) instead of crashing while it
    builds the device_action payload from the expired ORM instance.
    """
    holder = _create_user(db_session, "Deleted Tag Holder")
    colleague = _create_user(db_session, "Deleted Tag Colleague")
    dev = _create_device(db_session, 1)
    tag_uid = "04A2B3C4D6"
    bind_uid_to_device(db_session, dev, tag_uid, hmac_key)
    DeviceRepository.borrow(db_session, dev, holder.id)
    db_session.commit()

    session_mgr = SessionManager(timeout_seconds=120)
    session_mgr.start_session(colleague)
    _hook_delete_before_service(monkeypatch, "return_device", dev.id)

    result = handle_insert(db_session, tag_uid, hmac_key, session_mgr)

    assert result.event == "device_action"
    assert result.payload["success"] is False
    assert result.payload["action"] == "return"
    assert result.payload["message"] == "Device not found."
    assert result.payload["device_id"] == dev.id
    assert result.payload["device_name"] == dev.name
    assert result.payload["pm_number"] == dev.pm_number
    assert result.payload["locker_slot"] == dev.locker_slot
    assert result.payload["borrowed_count"] == 0
    assert result.payload["max_borrows"] == 15


def test_logged_in_borrow_tap_of_concurrently_deleted_tag_is_refused(
    db_session, hmac_key, monkeypatch
) -> None:
    """Logged-in tap on a deleted available tag is refused, not a crash.

    The AVAILABLE branch of _auto_intent builds its device_action payload
    after borrow_device returns the generic not-found refusal; the payload
    must still carry the pre-delete device scalars.
    """
    colleague = _create_user(db_session, "Borrow Tap Colleague")
    dev = _create_device(db_session, 1)
    tag_uid = "04A2B3C4D7"
    bind_uid_to_device(db_session, dev, tag_uid, hmac_key)
    db_session.commit()

    session_mgr = SessionManager(timeout_seconds=120)
    session_mgr.start_session(colleague)
    _hook_delete_before_service(monkeypatch, "borrow_device", dev.id)

    result = handle_insert(db_session, tag_uid, hmac_key, session_mgr)

    assert result.event == "device_action"
    assert result.payload["success"] is False
    assert result.payload["action"] == "refused"
    assert result.payload["device_id"] == dev.id
    assert result.payload["device_name"] == dev.name
    assert result.payload["pm_number"] == dev.pm_number
    assert result.payload["locker_slot"] == dev.locker_slot
    assert result.cli_message == f"Could not borrow {dev.name}."


def test_return_after_concurrent_device_delete_is_treated_as_not_found(
    db_session,
) -> None:
    """A device deleted while a tap waited on USER_STATE_LOCK is re-read and
    reported as not found instead of returning a stale identity-map row."""
    user_a = _create_user(db_session, "Original Holder")
    colleague = _create_user(db_session, "Colleague Returner")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess_a = SessionManager().start_session(user_a)
    assert LockerService.borrow_device(db_session, sess_a, dev.id).success is True

    # The tap router loaded the device before LockerService took the lock, so
    # find_by_id alone would replay the stale identity-map instance.
    assert DeviceRepository.find_by_id(db_session, dev.id) is dev

    _delete_device_concurrently(dev.id)

    sess_b = SessionManager().start_session(colleague)
    ok, message = LockerService.return_device(
        db_session, sess_b, dev.id, allow_other_borrower=True
    )
    assert ok is False
    assert message == "Device not found."


def test_return_after_concurrent_owner_edit_credits_current_borrower(
    db_session,
) -> None:
    """A dashboard owner edit committed while a tap waited on the lock is
    visible: the RETURN log credits the fresh current borrower, not the
    borrower recorded in the tap session's stale identity-map row."""
    user_a = _create_user(db_session, "Vacationing Holder")
    user_b = _create_user(db_session, "Relief Holder")
    colleague = _create_user(db_session, "Colleague Returner")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess_a = SessionManager().start_session(user_a)
    assert LockerService.borrow_device(db_session, sess_a, dev.id).success is True
    assert DeviceRepository.find_by_id(db_session, dev.id) is dev

    # A dashboard thread reassigns the device to user_b and commits while
    # the tap is waiting on USER_STATE_LOCK.
    other = get_session_factory()()
    try:
        DeviceRepository.borrow(other, other.get(Device, dev.id), user_b.id)
        other.commit()
    finally:
        other.close()

    sess_b = SessionManager().start_session(colleague)
    ok, message = LockerService.return_device(
        db_session, sess_b, dev.id, allow_other_borrower=True
    )
    assert ok is True
    assert message == f"{dev.name} returned."

    txns = TransactionRepository.get_device_history(db_session, dev.id)
    returns = [t for t in txns if t.transaction_type == TransactionType.RETURN]
    borrows = [t for t in txns if t.transaction_type == TransactionType.BORROW]
    assert len(returns) == 1
    assert returns[0].user_id == user_b.id
    assert returns[0].performed_by_id == colleague.id
    assert len(borrows) == 1
    assert borrows[0].user_id == user_a.id


def test_borrow_after_concurrent_device_delete_is_refused(db_session) -> None:
    """Borrowing a device deleted while the tap waited on the lock is
    refused with the generic not-found outcome, never a stale loan."""
    user = _create_user(db_session, "Would-be Borrower")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess = SessionManager().start_session(user)
    assert DeviceRepository.find_by_id(db_session, dev.id) is dev

    _delete_device_concurrently(dev.id)

    outcome = LockerService.borrow_device(db_session, sess, dev.id)
    assert not outcome
    assert outcome.reason == ""
    assert outcome.device is None


def test_unattended_return_after_concurrent_device_delete_returns_false(
    db_session,
) -> None:
    """An idle unattended return of a concurrently deleted device fails
    cleanly instead of flushing against a deleted row."""
    user = _create_user(db_session, "Idle Holder")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess = SessionManager().start_session(user)
    assert LockerService.borrow_device(db_session, sess, dev.id).success is True
    assert DeviceRepository.find_by_id(db_session, dev.id) is dev

    _delete_device_concurrently(dev.id)

    assert LockerService.return_unattended(db_session, dev.id) is False


def test_transfer_after_concurrent_device_delete_is_refused(db_session) -> None:
    """The direct transfer API endpoint also treats a concurrently deleted
    device as not found instead of transferring a stale identity-map row."""
    holder = _create_user(db_session, "Transfer Holder")
    receiver = _create_user(db_session, "Transfer Receiver")
    dev = _create_device(db_session, 1)
    db_session.commit()

    sess_holder = SessionManager().start_session(holder)
    assert LockerService.borrow_device(db_session, sess_holder, dev.id).success is True
    assert DeviceRepository.find_by_id(db_session, dev.id) is dev

    _delete_device_concurrently(dev.id)

    sess_receiver = SessionManager().start_session(receiver)
    outcome = LockerService.transfer_device(db_session, sess_receiver, dev.id)
    assert not outcome
    assert outcome.reason == ""
    assert outcome.device is None

