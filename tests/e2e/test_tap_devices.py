"""
File: test_tap_devices.py
Description: End-to-end device-tag tap coverage through the real NFC bridge.
             Boots create_app() via the ``e2e`` factory — no AppContext mocks —
             so every assertion rides dev/tap -> FakeNFCReader -> bridge loop
             -> tap_router -> SessionManager/LockerService -> SSE + SQLite.
Project: smart_locker/tests/e2e
Notes: Each test gets a fresh in-memory StaticPool DB via the ``e2e`` fixture.
       Taps are asynchronous: always wait_event() for the SSE that proves the
       bridge finished before asserting DB state.
"""

from smart_locker.database.models import Device, DeviceStatus, TransactionType
from smart_locker.database.repositories import TransactionRepository
from tests.e2e.helpers import add_device, add_user, get_device

# Simulated UIDs — hex-like strings, unique within each test. The DB is fresh
# per test, so constants can repeat safely across tests.
CARD_USER = "0A10000001"
CARD_A = "0A1000000A"
CARD_B = "0A1000000B"
CARD_HOLDER = "0A1000000C"
TAG_AVAILABLE = "0A20000001"
TAG_BORROW = "0A20000002"
TAG_OWNED = "0A20000003"
TAG_UNATTENDED = "0A20000004"
TAG_HANDOVER = "0A20000005"
TAG_OVERLAY = "0A20000006"
TAG_MAINTENANCE = "0A20000007"
TAG_CAL_DUE = "0A20000008"
TAG_HANDOVER_CAL = "0A20000009"
TAG_HANDOVER_LIMIT = "0A2000000A"
TAG_MULTI_OK = "0A2000000C"
TAG_MULTI_LATE = "0A2000000D"


def _login(h, card_uid: str) -> dict:
    """Tap a work card and wait for the session to open."""
    h.tap(card_uid)
    return h.wait_event("auth_success")


def _mark_borrowed(h, device_id: int, borrower_id: int) -> None:
    """Seed a device as BORROWED by ``borrower_id`` directly in the shared DB."""
    with h.db() as db:
        device = db.get(Device, device_id)
        device.status = DeviceStatus.BORROWED
        device.current_borrower_id = borrower_id
        db.commit()


def _device_txns(h, device_id: int) -> list[dict]:
    """TransactionLog rows for one device, most recent first, as plain dicts."""
    with h.db() as db:
        rows = TransactionRepository.get_device_history(db, device_id)
        return [
            {
                "user_id": t.user_id,
                "type": t.transaction_type,
                "notes": t.notes,
                "performed_by_id": t.performed_by_id,
            }
            for t in rows
        ]


def test_idle_tap_on_available_tag_shows_hint_only(e2e):
    """Idle kiosk + available sticker: hint SSE, no session, no borrow."""
    h = e2e()
    device_id = add_device(
        h, name="Fluke 87V", pm_number="PM-9001", locker_slot=21,
        tag_uid=TAG_AVAILABLE,
    )

    h.tap(TAG_AVAILABLE)

    payload = h.wait_event("device_tag_idle")
    assert payload["message"] == "Tap your work card first."

    assert h.client.get("/api/session").json()["active"] is False
    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    assert _device_txns(h, device_id) == []


def test_session_tap_on_available_tag_borrows_device(e2e):
    """Logged-in + available sticker: auto-intent borrow, DB and audit row."""
    h = e2e()
    user_id = add_user(h, CARD_USER, display_name="Borrower B")
    device_id = add_device(
        h, name="Scope", pm_number="PM-9002", locker_slot=22, tag_uid=TAG_BORROW
    )

    _login(h, CARD_USER)
    h.tap(TAG_BORROW)

    payload = h.wait_event("device_action")
    assert payload["success"] is True
    assert payload["action"] == "borrow"
    assert payload["message"] == "Scope borrowed."
    assert payload["device_id"] == device_id
    assert payload["device_name"] == "Scope"
    assert payload["pm_number"] == "PM-9002"
    assert payload["locker_slot"] == 22
    # No calibration date: both calibration overlay fields are None.
    assert payload["calibration_state"] is None
    assert payload["calibration_warning"] is None
    assert payload["borrowed_count"] == 1
    assert payload["max_borrows"] == 15

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_id

    txns = _device_txns(h, device_id)
    assert len(txns) == 1
    assert txns[0]["type"] == TransactionType.BORROW
    assert txns[0]["user_id"] == user_id
    assert txns[0]["performed_by_id"] is None

    # Auto-intent keeps the kiosk session open for the next tap.
    assert h.client.get("/api/session").json()["active"] is True


def test_session_tap_on_own_borrowed_tag_returns_device(e2e):
    """Second tap of a sticker on a device the same user holds returns it."""
    h = e2e()
    user_id = add_user(h, CARD_USER, display_name="Borrower B")
    device_id = add_device(
        h, name="Camera", pm_number="PM-9003", locker_slot=23, tag_uid=TAG_OWNED
    )

    _login(h, CARD_USER)
    h.tap(TAG_OWNED)
    borrow = h.wait_event("device_action")
    assert borrow["action"] == "borrow"

    h.tap(TAG_OWNED)

    returned = h.wait_event("device_action")
    assert returned["success"] is True
    assert returned["action"] == "return"
    assert returned["message"] == "Camera returned."
    assert returned["device_id"] == device_id
    assert returned["device_name"] == "Camera"
    assert returned["pm_number"] == "PM-9003"
    assert returned["locker_slot"] == 23
    assert returned["borrowed_count"] == 0
    assert returned["max_borrows"] == 15

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None

    txns = _device_txns(h, device_id)
    assert [t["type"] for t in txns] == [
        TransactionType.RETURN,
        TransactionType.BORROW,
    ]
    assert all(t["user_id"] == user_id for t in txns)
    assert all(t["performed_by_id"] is None for t in txns)


def test_idle_tap_on_borrowed_tag_returns_unattended(e2e):
    """Idle kiosk + sticker on a borrowed device: cardless unattended return."""
    h = e2e()
    user_id = add_user(h, CARD_HOLDER, display_name="Away User")
    device_id = add_device(
        h, name="Drill", pm_number="PM-9004", locker_slot=24,
        tag_uid=TAG_UNATTENDED,
    )
    _mark_borrowed(h, device_id, user_id)

    # No work-card login — the kiosk is idle when the sticker is tapped.
    h.tap(TAG_UNATTENDED)

    payload = h.wait_event("device_action")
    assert payload["success"] is True
    assert payload["action"] == "return"
    assert payload["message"] == "Drill returned."
    assert payload["device_id"] == device_id
    assert payload["locker_slot"] == 24

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    assert h.client.get("/api/session").json()["active"] is False

    txns = _device_txns(h, device_id)
    assert len(txns) == 1
    # The original borrower stays on the log; notes record no card was shown.
    assert txns[0]["type"] == TransactionType.RETURN
    assert txns[0]["user_id"] == user_id
    assert txns[0]["notes"] == "returned at kiosk without card"


def test_tap_on_other_users_device_requests_handover_then_transfer(e2e):
    """User B taps a tag held by A: 1st tap returns A's loan, 2nd tap borrows for B."""
    h = e2e()
    user_a = add_user(h, CARD_A, display_name="User A")
    user_b = add_user(h, CARD_B, display_name="User B")
    device_id = add_device(
        h, name="Analyzer", pm_number="PM-9005", locker_slot=25,
        tag_uid=TAG_HANDOVER,
    )
    _mark_borrowed(h, device_id, user_a)

    _login(h, CARD_B)
    h.tap(TAG_HANDOVER)

    first = h.wait_event("device_action")
    assert first["success"] is True
    assert first["action"] == "return"
    assert first["message"] == "Analyzer returned."
    assert first["device_id"] == device_id
    assert first["device_name"] == "Analyzer"
    assert first["pm_number"] == "PM-9005"
    assert first["locker_slot"] == 25
    assert first["borrowed_count"] == 0
    assert first["max_borrows"] == 15
    h.assert_no_event("handover_requested", within=0.3)

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None

    # Second tap of the same tag while B's session is still open borrows it for B.
    h.tap(TAG_HANDOVER)
    second = h.wait_event("device_action")
    assert second["success"] is True
    assert second["action"] == "borrow"
    assert second["message"] == "Analyzer borrowed."
    assert second["device_id"] == device_id
    assert second["device_name"] == "Analyzer"
    assert second["pm_number"] == "PM-9005"
    assert second["locker_slot"] == 25
    assert second["borrowed_count"] == 1
    assert second["max_borrows"] == 15

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_b

    # One return row for A (performed by B) and one borrow row for B preserve the audit trail.
    txns = _device_txns(h, device_id)
    assert len(txns) == 2
    by_type = {t["type"]: t for t in txns}
    assert by_type[TransactionType.RETURN]["user_id"] == user_a
    assert by_type[TransactionType.RETURN]["performed_by_id"] == user_b
    assert by_type[TransactionType.BORROW]["user_id"] == user_b
    assert by_type[TransactionType.BORROW]["performed_by_id"] is None


def test_admin_overlay_suppresses_device_auto_intent(e2e):
    """Overlay open: sticker tap shows a hint instead of borrowing/returning."""
    h = e2e()
    add_user(h, CARD_USER, display_name="Borrower B")
    device_id = add_device(
        h, name="Suppressed", pm_number="PM-9006", locker_slot=26,
        tag_uid=TAG_OVERLAY,
    )

    _login(h, CARD_USER)
    h.ctx.admin_overlay_open = True
    assert h.client.get("/api/session").json()["overlay"] is True

    h.tap(TAG_OVERLAY)

    payload = h.wait_event("device_tag_idle")
    assert (
        payload["message"]
        == "Close ADMIN MODE or use Borrow to check out a device."
    )
    h.assert_no_event("device_action", within=1.0)

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert _device_txns(h, device_id) == []

    # The next work-card tap still ends the session and clears the flag.
    h.tap(CARD_USER)
    h.wait_event("session_ended")
    assert h.ctx.admin_overlay_open is False
    assert h.client.get("/api/session").json()["active"] is False


def test_session_tap_on_maintenance_tag_reports_borrow_failure(e2e):
    """MAINTENANCE is not borrowable: session tap emits a failed device_action."""
    h = e2e()
    add_user(h, CARD_USER, display_name="Borrower B")
    device_id = add_device(
        h, name="In Repair", pm_number="PM-9007", locker_slot=27,
        tag_uid=TAG_MAINTENANCE, status="maintenance",
    )

    _login(h, CARD_USER)
    h.tap(TAG_MAINTENANCE)

    payload = h.wait_event("device_action")
    assert payload["success"] is False
    assert payload["action"] == "refused"
    assert payload["message"] == "Could not borrow In Repair: in maintenance."
    assert payload["device_id"] == device_id
    assert payload["locker_slot"] == 27

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.MAINTENANCE
    assert device.current_borrower_id is None
    assert _device_txns(h, device_id) == []

    # The failed action leaves the kiosk session open.
    assert h.client.get("/api/session").json()["active"] is True


def test_session_tap_on_cal_due_tag_borrows_with_warning(e2e):
    """Calibration due today borrows with a warning in SSE and audit notes."""
    from datetime import date

    h = e2e()
    user_id = add_user(h, CARD_USER, display_name="Borrower C")
    device_id = add_device(
        h, name="Old Meter", pm_number="PM-9008", locker_slot=28,
        tag_uid=TAG_CAL_DUE, calibration_due=date.today(),
    )

    _login(h, CARD_USER)
    h.tap(TAG_CAL_DUE)

    payload = h.wait_event("device_action")
    assert payload["success"] is True
    assert payload["action"] == "borrow"
    assert payload["message"] == "Old Meter borrowed."
    assert payload["device_id"] == device_id
    assert payload["pm_number"] == "PM-9008"
    assert payload["calibration_state"] == "due"
    assert "Warning: Calibration is due today" in payload["calibration_warning"]

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_id
    txns = _device_txns(h, device_id)
    assert len(txns) == 1
    assert txns[0]["type"] == TransactionType.BORROW
    assert "Warning: Calibration is due today" in (txns[0]["notes"] or "")

    assert h.client.get("/api/session").json()["active"] is True


def test_rapid_multi_device_tag_borrows_emit_full_overlay_payloads(e2e):
    """Two back-to-back sticker borrows in one session each emit a full
    device_action overlay payload with incrementing borrowed_count."""
    from datetime import date, timedelta

    h = e2e()
    add_user(h, CARD_USER, display_name="Rapid Borrower")
    ok_id = add_device(
        h, name="Meter OK", pm_number="PM-9401", locker_slot=31,
        tag_uid=TAG_MULTI_OK,
    )
    due = date.today() - timedelta(days=1)
    late_id = add_device(
        h, name="Meter Late", pm_number="PM-9402", locker_slot=32,
        tag_uid=TAG_MULTI_LATE, calibration_due=due,
    )

    _login(h, CARD_USER)

    # First tap: OK calibration device.
    h.tap(TAG_MULTI_OK)
    first = h.wait_event("device_action")
    assert first["success"] is True
    assert first["action"] == "borrow"
    assert first["device_id"] == ok_id
    assert first["device_name"] == "Meter OK"
    assert first["pm_number"] == "PM-9401"
    assert first["locker_slot"] == 31
    assert first["calibration_state"] is None
    assert first["calibration_warning"] is None
    assert first["borrowed_count"] == 1

    # Second tap, no re-login: overdue-calibration device still borrows, and
    # the slot overlay payload carries its warning plus the new count.
    h.tap(TAG_MULTI_LATE)
    second = h.wait_event("device_action")
    assert second["success"] is True
    assert second["action"] == "borrow"
    assert second["device_id"] == late_id
    assert second["device_name"] == "Meter Late"
    assert second["pm_number"] == "PM-9402"
    assert second["locker_slot"] == 32
    assert second["calibration_state"] == "overdue"
    assert second["calibration_warning"] == (
        f"Warning: Calibration is overdue by 1 day(s) (due {due.isoformat()})."
    )
    assert second["borrowed_count"] == 2

    # Both units are out to the same user and the session stays open.
    assert get_device(h, ok_id).status == DeviceStatus.BORROWED
    assert get_device(h, late_id).status == DeviceStatus.BORROWED
    assert h.client.get("/api/session").json()["active"] is True


def test_handover_prompt_emitted_for_overdue_device(e2e):
    """B taps A's overdue unit: 1st tap returns it, 2nd tap borrows with calibration warning."""
    from datetime import date, timedelta

    h = e2e()
    user_a = add_user(h, CARD_A, display_name="User A")
    user_b = add_user(h, CARD_B, display_name="User B")
    due = date.today() - timedelta(days=1)
    device_id = add_device(
        h, name="Overdue Meter", pm_number="PM-9009", locker_slot=29,
        tag_uid=TAG_HANDOVER_CAL, calibration_due=due,
    )
    _mark_borrowed(h, device_id, user_a)

    _login(h, CARD_B)
    h.tap(TAG_HANDOVER_CAL)

    first = h.wait_event("device_action")
    assert first["success"] is True
    assert first["action"] == "return"
    assert first["message"] == "Overdue Meter returned."
    assert first["device_id"] == device_id
    assert first["device_name"] == "Overdue Meter"
    h.assert_no_event("handover_requested", within=0.3)

    # Second tap borrows the now-available overdue device with calibration warning.
    h.tap(TAG_HANDOVER_CAL)
    second = h.wait_event("device_action")
    expected_warn = f"Warning: Calibration is overdue by 1 day(s) (due {due.isoformat()})."
    assert second["success"] is True
    assert second["action"] == "borrow"
    assert second["device_id"] == device_id
    assert second["device_name"] == "Overdue Meter"
    assert second["calibration_state"] == "overdue"
    assert second["calibration_warning"] == expected_warn

    assert h.client.get("/api/session").json()["active"] is True


def test_handover_prompt_suppressed_at_borrow_limit(e2e):
    """User B at max_borrows(): 1st tap returns A's unit, 2nd tap refuses borrow at limit."""
    from config.settings import max_borrows

    limit = max_borrows()
    h = e2e()
    user_a = add_user(h, CARD_A, display_name="User A")
    user_b = add_user(h, CARD_B, display_name="User B")
    for i in range(limit):
        held_id = add_device(
            h, name=f"B-Unit-{i}", pm_number=f"PM-91{i:02d}",
            locker_slot=40 + i,
        )
        _mark_borrowed(h, held_id, user_b)
    device_id = add_device(
        h, name="Handover Target", pm_number="PM-9199", locker_slot=40 + limit,
        tag_uid=TAG_HANDOVER_LIMIT,
    )
    _mark_borrowed(h, device_id, user_a)

    _login(h, CARD_B)
    h.tap(TAG_HANDOVER_LIMIT)

    # 1st tap returns User A's unit to the locker even though User B is at max_borrows().
    first = h.wait_event("device_action")
    assert first["success"] is True
    assert first["action"] == "return"
    assert first["message"] == "Handover Target returned."
    assert first["device_id"] == device_id
    assert first["borrowed_count"] == limit
    h.assert_no_event("handover_requested", within=0.3)

    # 2nd tap attempts to borrow the now-available unit for User B and is refused at limit.
    h.tap(TAG_HANDOVER_LIMIT)
    payload = h.wait_event("device_action")
    assert payload["success"] is False
    assert payload["action"] == "refused"
    assert payload["message"] == (
        f"Could not borrow Handover Target: "
        f"borrow limit reached ({limit}/{limit})."
    )
    assert payload["device_id"] == device_id

    # The unit remains AVAILABLE in the locker with only the return transaction logged.
    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    txns = _device_txns(h, device_id)
    assert len(txns) == 1
    assert txns[0]["type"] == TransactionType.RETURN
    assert txns[0]["user_id"] == user_a
    assert txns[0]["performed_by_id"] == user_b
    assert h.client.get("/api/session").json()["active"] is True


def test_shared_slot_devices_borrow_independently(e2e):
    """Two tagged devices in one slot: borrowing one leaves the other free."""
    h = e2e()
    user_id = add_user(h, CARD_USER, display_name="Sharer")
    first_id = add_device(
        h, name="Shared A", pm_number="PM-9201", locker_slot=12,
        tag_uid=TAG_AVAILABLE,
    )
    second_id = add_device(
        h, name="Shared B", pm_number="PM-9202", locker_slot=12,
        tag_uid="0A2000000B",
    )

    _login(h, CARD_USER)
    h.tap(TAG_AVAILABLE)

    payload = h.wait_event("device_action")
    assert payload["success"] is True
    assert payload["action"] == "borrow"
    assert payload["locker_slot"] == 12

    first = get_device(h, first_id)
    second = get_device(h, second_id)
    assert first.status == DeviceStatus.BORROWED
    assert first.current_borrower_id == user_id
    # The slot-mate is untouched.
    assert second.status == DeviceStatus.AVAILABLE
    assert second.current_borrower_id is None

    # The dashboard Locker feed lists both rows in the shared slot.
    rows = h.client.get("/api/dashboard/devices").json()
    pair = [d for d in rows if d["locker_slot"] == 12]
    assert {d["pm_number"] for d in pair} == {"PM-9201", "PM-9202"}
    by_pm = {d["pm_number"]: d for d in pair}
    assert by_pm["PM-9201"]["status"] == "borrowed"
    assert by_pm["PM-9202"]["status"] == "available"


def test_idle_tap_on_overdue_borrowed_tag_returns_unattended(e2e):
    """An overdue borrowed unit returns via an idle sticker tap — returns are
    never blocked by calibration state."""
    from datetime import date, timedelta
    h = e2e()
    user_id = add_user(h, CARD_USER, display_name="Overdue Holder")
    device_id = add_device(
        h, name="Stale Scope", pm_number="PM-9301", locker_slot=21,
        tag_uid=TAG_UNATTENDED,
        calibration_due=date.today() - timedelta(days=5),
    )
    _mark_borrowed(h, device_id, user_id)

    # Idle kiosk, no work card: the borrowed sticker returns unattended.
    h.tap(TAG_UNATTENDED)
    payload = h.wait_event("device_action")
    assert payload["success"] is True
    assert payload["action"] == "return"

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None
    assert _device_txns(h, device_id)[0]["type"] == TransactionType.RETURN
