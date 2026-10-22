"""
File: tests/test_locker_service.py
Description: Unit and contract tests for LockerService per-user borrow limits
             (default 15, dynamically configurable via SMART_LOCKER_MAX_BORROWS),
             tap_router live borrowed_count/max_borrows SSE payloads, and the
             kiosk frontend dynamic maxBorrows contract.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_locker_service.py -v
"""

from pathlib import Path

from smart_locker.auth.session_manager import SessionManager, UserSession
from smart_locker.auth.tap_router import bind_uid_to_device, handle_insert
from smart_locker.database.repositories import DeviceRepository, UserRepository
from smart_locker.security.hashing import compute_uid_hmac
from smart_locker.services.locker_service import LoanOutcome, LockerService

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


def _create_device(db_session, index: int):
    """Create an available test device in slot ``index``."""
    return DeviceRepository.create(
        db_session,
        name=f"Device-{index:02d}",
        device_type="Tool",
        pm_number=f"PM-{index:03d}",
        locker_slot=index,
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
