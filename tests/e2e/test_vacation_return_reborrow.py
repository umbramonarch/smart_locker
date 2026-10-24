"""
File: test_vacation_return_reborrow.py
Description: End-to-end tests for the Plan 09 two-step Return -> Borrow flow
             and dashboard transaction history PM number tracking.
Project: smart_locker
Notes: Run with: python -m pytest tests/e2e/test_vacation_return_reborrow.py -v
"""

from smart_locker.database.models import Device, DeviceStatus, TransactionType
from smart_locker.database.repositories import TransactionRepository
from tests.e2e.helpers import add_device, add_user, get_device

CARD_VACATION_A = "0A1900000A"
CARD_USER_B = "0A1900000B"
TAG_PM_101 = "0A29000101"


def _login(h, card_uid: str) -> dict:
    """Tap a work card and wait for the session to open.

    Args:
        h: Active E2EHarness instance.
        card_uid: Simulated NFC card UID string.

    Returns:
        dict: SSE ``auth_success`` payload.
    """
    h.tap(card_uid)
    return h.wait_event("auth_success")


def _mark_borrowed(h, device_id: int, borrower_id: int) -> None:
    """Seed a device as BORROWED by ``borrower_id`` directly in the shared DB.

    Args:
        h: Active E2EHarness instance.
        device_id: Primary key of the device.
        borrower_id: Primary key of the borrower user.
    """
    with h.db() as db:
        device = db.get(Device, device_id)
        device.status = DeviceStatus.BORROWED
        device.current_borrower_id = borrower_id
        db.commit()


def test_idle_return_then_login_and_reborrow(e2e):
    """Idle tag tap returns a vacationing colleague's device; card login + second tap borrows it."""
    h = e2e()
    user_a = add_user(h, CARD_VACATION_A, display_name="Vacationing User A")
    user_b = add_user(h, CARD_USER_B, display_name="User B")
    device_id = add_device(
        h,
        name="Fluke Scope",
        pm_number="PM-101",
        locker_slot=11,
        tag_uid=TAG_PM_101,
    )
    _mark_borrowed(h, device_id, user_a)

    # Step 1: User B walks up to the idle kiosk and taps PM-101's NFC tag.
    h.tap(TAG_PM_101)
    ret_event = h.wait_event("device_action")
    assert ret_event["success"] is True
    assert ret_event["action"] == "return"
    assert ret_event["message"] == "Fluke Scope returned."
    assert ret_event["device_id"] == device_id
    assert ret_event["device_name"] == "Fluke Scope"
    assert ret_event["pm_number"] == "PM-101"
    assert ret_event["locker_slot"] == 11

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    assert h.client.get("/api/session").json()["active"] is False

    # Step 2: User B taps their work card (logs in) and taps PM-101's NFC tag.
    _login(h, CARD_USER_B)
    h.tap(TAG_PM_101)
    borrow_event = h.wait_event("device_action")
    assert borrow_event["success"] is True
    assert borrow_event["action"] == "borrow"
    assert borrow_event["message"] == "Fluke Scope borrowed."
    assert borrow_event["device_id"] == device_id
    assert borrow_event["device_name"] == "Fluke Scope"
    assert borrow_event["pm_number"] == "PM-101"
    assert borrow_event["locker_slot"] == 11
    assert borrow_event["borrowed_count"] == 1

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_b

    # Step 3: Verify GET /api/dashboard/transactions returns both transactions
    # in reverse chronological order (newest-first) with pm_number, device_name,
    # and user_name.
    resp = h.client.get("/api/dashboard/transactions")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 2

    newest, oldest = rows[0], rows[1]
    assert newest["transaction_type"] == "borrow"
    assert newest["user_name"] == "User B"
    assert newest["pm_number"] == "PM-101"
    assert newest["device_name"] == "Fluke Scope"
    assert newest["performed_by"] == ""

    assert oldest["transaction_type"] == "return"
    assert oldest["user_name"] == "Vacationing User A"
    assert oldest["pm_number"] == "PM-101"
    assert oldest["device_name"] == "Fluke Scope"
    assert oldest["notes"] == "returned at kiosk without card"


def test_logged_in_two_tap_return_then_reborrow(e2e):
    """Logged-in User B taps User A's borrowed tag once to return it and a second time to borrow it."""
    h = e2e()
    user_a = add_user(h, CARD_VACATION_A, display_name="Vacationing User A")
    user_b = add_user(h, CARD_USER_B, display_name="User B")
    device_id = add_device(
        h,
        name="Signal Generator",
        pm_number="PM-101",
        locker_slot=12,
        tag_uid=TAG_PM_101,
    )
    _mark_borrowed(h, device_id, user_a)

    # User B logs in first with their work card.
    _login(h, CARD_USER_B)

    # First tap of PM-101 returns the device from Vacationing User A.
    h.tap(TAG_PM_101)
    first_event = h.wait_event("device_action")
    assert first_event["success"] is True
    assert first_event["action"] == "return"
    assert first_event["message"] == "Signal Generator returned."
    assert first_event["device_id"] == device_id
    assert first_event["device_name"] == "Signal Generator"
    assert first_event["pm_number"] == "PM-101"
    assert first_event["locker_slot"] == 12
    assert first_event["borrowed_count"] == 0
    h.assert_no_event("handover_requested", within=0.3)

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    # Session remains open for the second tap.
    assert h.client.get("/api/session").json()["active"] is True

    # Second tap of PM-101 in the same session borrows it under User B.
    h.tap(TAG_PM_101)
    second_event = h.wait_event("device_action")
    assert second_event["success"] is True
    assert second_event["action"] == "borrow"
    assert second_event["message"] == "Signal Generator borrowed."
    assert second_event["device_id"] == device_id
    assert second_event["device_name"] == "Signal Generator"
    assert second_event["pm_number"] == "PM-101"
    assert second_event["locker_slot"] == 12
    assert second_event["borrowed_count"] == 1

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_b

    with h.db() as db:
        db_txns = TransactionRepository.get_device_history(db, device_id)
        assert len(db_txns) == 2
        assert db_txns[0].transaction_type == TransactionType.BORROW
        assert db_txns[0].user_id == user_b
        assert db_txns[1].transaction_type == TransactionType.RETURN
        assert db_txns[1].user_id == user_a
        assert db_txns[1].performed_by_id == user_b

    rows = h.client.get("/api/dashboard/transactions").json()
    assert len(rows) == 2
    assert rows[0]["transaction_type"] == "borrow"
    assert rows[0]["user_name"] == "User B"
    assert rows[0]["pm_number"] == "PM-101"
    assert rows[0]["device_name"] == "Signal Generator"
    assert rows[0]["performed_by"] == ""

    assert rows[1]["transaction_type"] == "return"
    assert rows[1]["user_name"] == "Vacationing User A"
    assert rows[1]["pm_number"] == "PM-101"
    assert rows[1]["device_name"] == "Signal Generator"
    assert rows[1]["performed_by"] == "User B"


def test_transaction_history_preserves_pm_number_after_device_deletion(e2e):
    """Deleting a device preserves pm_number on historical transactions via device_pm_snapshot."""
    h = e2e()
    user_a = add_user(h, CARD_VACATION_A, display_name="Vacationing User A")
    user_b = add_user(h, CARD_USER_B, display_name="User B")
    device_id = add_device(
        h,
        name="Thermal Camera",
        pm_number="PM-101",
        locker_slot=14,
        tag_uid=TAG_PM_101,
    )
    _mark_borrowed(h, device_id, user_a)

    # Logged-in two-step Return -> Borrow, then return before deleting.
    _login(h, CARD_USER_B)
    h.tap(TAG_PM_101)
    assert h.wait_event("device_action")["action"] == "return"

    h.tap(TAG_PM_101)
    assert h.wait_event("device_action")["action"] == "borrow"

    h.tap(TAG_PM_101)
    assert h.wait_event("device_action")["action"] == "return"

    # Permanently delete PM-101 via the dashboard endpoint.
    del_resp = h.client.delete(f"/api/dashboard/devices/{device_id}")
    assert del_resp.status_code == 200
    assert get_device(h, device_id) is None

    # All historical transactions still report pm_number == "PM-101" and device_name.
    rows = h.client.get("/api/dashboard/transactions").json()
    assert len(rows) == 3
    for row in rows:
        assert row["pm_number"] == "PM-101"
        assert row["device_name"] == "Thermal Camera"
    assert [r["transaction_type"] for r in rows] == ["return", "borrow", "return"]
    assert [r["user_name"] for r in rows] == [
        "User B",
        "User B",
        "Vacationing User A",
    ]
