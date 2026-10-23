"""
File: test_tap_registration.py
Description: Registration and device-tag-bind E2E tests driven by real NFC
             taps through the FakeNFCReader -> bridge -> _dispatch_insert
             pipeline. Covers self-registration (approved-name gate, enrolled
             card / device-tag rejection, window expiry, cancel), admin-
             initiated registration, and admin / dashboard tag-bind windows —
             including how work cards and borrowed-device tags interact with
             an armed bind window — plus the Plan 06 SQLite owner-edit flows:
             an admin-assigned loan for a registered user, and a cardless
             vacation user claiming their pending-card row at the kiosk.
Project: smart_locker/tests/e2e
Notes: PendingRegistration / PendingTagBind live on the real AppContext
       (h.ctx). Bind-window intercept semantics come from
       AppContext._dispatch_insert: a work card tapped during an armed bind
       logs in when no session is active (auth_success clears the window) and
       is ignored while a session is active; a borrowed-device tag performs an
       unattended return and leaves the window armed.
"""

from smart_locker.database.models import DeviceStatus
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    UserRepository,
)

from tests.e2e.helpers import add_device, add_user, get_device, uid_hmac_for

# Distinct UIDs — one per scenario so each tap classifies exactly as intended.
NEW_CARD_UID = "04EE00000001"       # fresh card completing self-registration
ENROLLED_UID = "04EE00000002"       # card already bound to a user row
DEVICE_TAG_UID = "04EE00000003"     # sticker already bound to a device row
WORK_UID = "04EE00000004"           # ordinary work card
ADMIN_UID = "04EE00000005"          # admin work card (for /api/admin/session)
ADMIN_REG_UID = "04EE00000006"      # card enrolled via admin registration
STICKER_UID = "04EE00000007"        # sticker bound via the kiosk admin bind
DASH_STICKER_UID = "04EE00000008"   # sticker bound via the dashboard bind
BORROWED_TAG_UID = "04EE00000009"   # sticker on a BORROWED device
USER_A_CARD_UID = "04EE00000010"    # registered card of a dashboard-assigned user
USER_A_STICKER_UID = "04EE00000011"  # sticker on the device assigned to User A
COLLEAGUE_B_CARD_UID = "04EE00000012"  # physical card of the vacation colleague
COLLEAGUE_B_STICKER_UID = "04EE00000013"  # sticker on the device assigned to B
UNKNOWN_UID = "04EEDDCCBBAA"        # no user or device row



def _add_registrant(h, name: str) -> None:
    """Seed one approved name in the registrants table (Excel Location list)."""
    with h.db() as db:
        RegistrantRepository.add_names(db, {name})
        db.commit()


def _start_admin_session(h) -> None:
    """Open a backend admin session via the 5-tap overlay endpoint."""
    r = h.client.post("/api/admin/session")
    assert r.status_code == 200, f"admin/session failed: {r.status_code} {r.text}"
    assert h.client.get("/api/session").json()["active"] is True


def _arm_dashboard_bind(h, pm_number: str) -> None:
    """Arm a 60s bind window via the public dashboard endpoint."""
    r = h.client.post(
        "/api/dashboard/bind-tag",
        json={"pm_number": pm_number},
    )
    assert r.status_code == 200, f"dashboard/bind-tag failed: {r.status_code} {r.text}"


def _add_borrowed_device(
    h, tag_uid: str, borrower_id: int, name: str, pm_number: str, locker_slot: int
) -> int:
    """Create a BORROWED device with a bound sticker and a borrower link."""
    with h.db() as db:
        device = DeviceRepository.create(
            db,
            name=name,
            device_type="Tool",
            pm_number=pm_number,
            locker_slot=locker_slot,
            status="borrowed",
            current_borrower_id=borrower_id,
        )
        DeviceRepository.bind_tag(db, device, uid_hmac_for(tag_uid))
        db.commit()
        return device.id


def test_self_registration_tap_enrolls_user(e2e):
    """Approved name + fresh card tap -> registration_success, then the card
    authenticates like any enrolled work card."""
    h = e2e()
    _add_registrant(h, "New Person")

    r = h.client.post("/api/register", json={"name": "New Person"})
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert h.ctx.pending_registration is not None

    h.tap(NEW_CARD_UID)
    payload = h.wait_event("registration_success")
    assert payload["user"]["name"] == "New Person"
    assert payload["user"]["role"] == "user"
    user_id = payload["user"]["id"]
    assert h.ctx.pending_registration is None

    # The user row exists with the HMAC of the tapped card.
    with h.db() as db:
        user = UserRepository.find_by_uid_hmac(db, uid_hmac_for(NEW_CARD_UID))
        assert user is not None
        assert user.id == user_id
        assert user.display_name == "New Person"

    # The freshly enrolled card now logs in normally.
    h.tap(NEW_CARD_UID)
    login = h.wait_event("auth_success")
    assert login["user"]["id"] == user_id
    assert login["user"]["name"] == "New Person"


def test_enrolled_card_tap_during_registration_fails(e2e):
    """A card already enrolled to a user is rejected as 'already registered'."""
    h = e2e()
    add_user(h, ENROLLED_UID, display_name="Existing User")
    _add_registrant(h, "New Person")

    r = h.client.post("/api/register", json={"name": "New Person"})
    assert r.status_code == 200

    h.tap(ENROLLED_UID)
    payload = h.wait_event("registration_failed")
    assert "already registered" in payload["reason"].lower()
    assert h.ctx.pending_registration is None

    # No second user was enrolled; the card still belongs to Existing User.
    with h.db() as db:
        users = UserRepository.list_all(db)
        assert len(users) == 1
        assert users[0].display_name == "Existing User"
    assert h.client.get("/api/session").json()["active"] is False


def test_device_tag_tap_during_registration_fails(e2e):
    """A sticker already bound to a device cannot enroll as a user card."""
    h = e2e()
    add_device(
        h,
        name="Tagged Camera",
        pm_number="PM-T1",
        locker_slot=1,
        tag_uid=DEVICE_TAG_UID,
    )
    _add_registrant(h, "New Person")

    r = h.client.post("/api/register", json={"name": "New Person"})
    assert r.status_code == 200

    h.tap(DEVICE_TAG_UID)
    payload = h.wait_event("registration_failed")
    assert "bound to a device" in payload["reason"].lower()
    assert h.ctx.pending_registration is None

    with h.db() as db:
        assert (
            UserRepository.find_by_uid_hmac(db, uid_hmac_for(DEVICE_TAG_UID))
            is None
        )


def test_register_rejects_name_not_on_approved_list(e2e):
    """POST /api/register with an unlisted name -> 403 and nothing armed."""
    h = e2e()

    r = h.client.post("/api/register", json={"name": "Not Listed"})

    assert r.status_code == 403
    assert h.ctx.pending_registration is None
    assert h.ctx.pending_tag_bind is None


def test_expired_registration_window_drops_and_tap_logs_in(e2e):
    """A tap after the 60s window classifies normally instead of enrolling."""
    h = e2e()
    user_id = add_user(h, WORK_UID, display_name="Known Worker")
    _add_registrant(h, "New Person")

    r = h.client.post("/api/register", json={"name": "New Person"})
    assert r.status_code == 200
    assert h.ctx.pending_registration is not None

    # Age the window past REGISTRATION_TIMEOUT_SECONDS (monotonic clock).
    h.ctx.pending_registration.created_at -= 120

    h.tap(WORK_UID)
    payload = h.wait_event("auth_success")
    assert payload["user"]["id"] == user_id
    assert h.ctx.pending_registration is None
    assert h.client.get("/api/session").json()["active"] is True


def test_register_cancel_clears_window_and_tap_classifies_normally(e2e):
    """POST /api/register/cancel drops the window; the next tap is a normal
    classification (unknown_tag while a session is active)."""
    h = e2e()
    add_user(h, ADMIN_UID, display_name="Admin User", role="admin")
    _add_registrant(h, "New Person")

    r = h.client.post("/api/register", json={"name": "New Person"})
    assert r.status_code == 200
    assert h.ctx.pending_registration is not None

    r = h.client.post("/api/register/cancel")
    assert r.status_code == 200
    assert r.json()["cancelled"] is True
    assert h.ctx.pending_registration is None

    # With an admin session active, an unknown UID emits unknown_tag — proof
    # the cancelled registration window no longer intercepts taps.
    _start_admin_session(h)

    h.tap(UNKNOWN_UID)
    payload = h.wait_event("unknown_tag")
    assert payload["event"] == "unknown_tag"
    assert h.ctx.pending_registration is None


def test_admin_register_enrolls_arbitrary_name(e2e):
    """Admin-initiated registration skips the approved-name list."""
    h = e2e()
    add_user(h, ADMIN_UID, display_name="Admin User", role="admin")
    _start_admin_session(h)

    r = h.client.post("/api/admin/register", json={"name": "Unlisted Person"})
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert h.ctx.pending_registration is not None

    h.tap(ADMIN_REG_UID)
    payload = h.wait_event("registration_success")
    assert payload["user"]["name"] == "Unlisted Person"
    assert payload["user"]["role"] == "user"
    assert h.ctx.pending_registration is None

    with h.db() as db:
        user = UserRepository.find_by_uid_hmac(db, uid_hmac_for(ADMIN_REG_UID))
        assert user is not None
        assert user.display_name == "Unlisted Person"

    # The leftover overlay session is ended so the next work-card tap is a
    # login, not a logout. broadcast_sse defers the queue put via
    # call_soon_threadsafe, so observing registration_success guarantees
    # _end_leftover_session() has already run.
    assert h.client.get("/api/session").json()["active"] is False


def test_admin_bind_tag_tap_binds_sticker(e2e):
    """Kiosk admin bind window + sticker tap -> tag_bind_success and the row
    carries the sticker HMAC."""
    h = e2e()
    add_user(h, ADMIN_UID, display_name="Admin User", role="admin")
    device_id = add_device(h, name="Bind Camera", pm_number="PM-B1", locker_slot=2)
    _start_admin_session(h)

    r = h.client.post(f"/api/admin/devices/{device_id}/bind-tag")
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert h.ctx.pending_tag_bind is not None
    assert h.ctx.pending_tag_bind.device_id == device_id

    h.tap(STICKER_UID)
    payload = h.wait_event("tag_bind_success")
    assert payload["device_id"] == device_id
    assert payload["device_name"] == "Bind Camera"
    assert payload["pm_number"] == "PM-B1"
    assert h.ctx.pending_tag_bind is None

    assert get_device(h, device_id).tag_hmac == uid_hmac_for(STICKER_UID)

    # The bind touch()es the session — it stays active, so /api/devices works.
    devices = h.client.get("/api/devices").json()
    row = next(d for d in devices if d["id"] == device_id)
    assert row["has_tag"] is True


def test_work_card_login_during_armed_bind_clears_window(e2e, monkeypatch):
    """With no session, a work card tapped during an armed bind passes the
    intercept, logs in, and auth_success clears the bind window."""
    h = e2e()
    user_id = add_user(h, WORK_UID, display_name="Bind Login User")
    device_id = add_device(h, name="Bind Target", pm_number="PM-B2", locker_slot=3)

    # Dashboard arm needs no kiosk session — the only way to hold a bind
    # window while logged out.
    _arm_dashboard_bind(h, "PM-B2")
    assert h.ctx.pending_tag_bind is not None

    h.tap(WORK_UID)
    payload = h.wait_event("auth_success")
    assert payload["user"]["id"] == user_id

    # auth_success cleared the armed bind window; the card was not bound.
    assert h.ctx.pending_tag_bind is None
    assert get_device(h, device_id).tag_hmac is None


def test_work_card_during_armed_bind_with_session_keeps_window(e2e):
    """While a session is active, a work card tapped during an armed bind is
    ignored entirely — no logout, no bind event, window kept."""
    h = e2e()
    add_user(h, ADMIN_UID, display_name="Admin User", role="admin")
    add_user(h, WORK_UID, display_name="Worker")
    device_id = add_device(h, name="Bind Target", pm_number="PM-B3", locker_slot=4)
    _start_admin_session(h)

    r = h.client.post(f"/api/admin/devices/{device_id}/bind-tag")
    assert r.status_code == 200
    assert h.ctx.pending_tag_bind is not None

    h.tap(WORK_UID)

    # The intercept returns early: nothing is broadcast for this tap.
    seen = h.assert_no_event("tag_bind_success", within=2.5)
    names = {e.get("event") for e in seen}
    assert "tag_bind_failed" not in names
    assert "session_ended" not in names
    assert "auth_success" not in names

    assert h.ctx.pending_tag_bind is not None
    assert h.ctx.pending_tag_bind.device_id == device_id
    assert h.client.get("/api/session").json()["active"] is True


def test_borrowed_tag_during_armed_bind_returns_and_keeps_window(
    e2e, monkeypatch
):
    """A borrowed-device sticker tapped during an armed bind performs an
    unattended return; device_action does not clear the bind window."""
    h = e2e()
    borrower_id = add_user(h, WORK_UID, display_name="Borrower")
    target_id = add_device(h, name="Bind Target", pm_number="PM-B4", locker_slot=5)
    borrowed_id = _add_borrowed_device(
        h,
        BORROWED_TAG_UID,
        borrower_id,
        name="Loaned Drill",
        pm_number="PM-L1",
        locker_slot=6,
    )

    _arm_dashboard_bind(h, "PM-B4")
    assert h.ctx.pending_tag_bind is not None

    h.tap(BORROWED_TAG_UID)
    payload = h.wait_event("device_action")
    assert payload["action"] == "return"
    assert payload["success"] is True
    assert payload["device_id"] == borrowed_id

    device = get_device(h, borrowed_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None

    # The armed bind window survives the unattended return...
    assert h.ctx.pending_tag_bind is not None
    assert h.ctx.pending_tag_bind.device_id == target_id

    # ...and the next sticker tap still completes the bind.
    h.tap(DASH_STICKER_UID)
    bound = h.wait_event("tag_bind_success")
    assert bound["device_id"] == target_id
    assert get_device(h, target_id).tag_hmac == uid_hmac_for(DASH_STICKER_UID)


def test_dashboard_bind_survives_register_cancel_and_completes(
    e2e, monkeypatch
):
    """A from_dashboard bind cannot be cleared by the public cancel endpoint
    and completes normally on the sticker tap."""
    h = e2e()
    device_id = add_device(h, name="Dash Cam", pm_number="PM-D1", locker_slot=7)

    # The endpoint is public — no header, no secret.
    _arm_dashboard_bind(h, "PM-D1")
    bind = h.ctx.pending_tag_bind
    assert bind is not None
    assert bind.device_id == device_id
    assert bind.from_dashboard is True

    # Public cancel reports nothing pending and must not clear the window.
    r = h.client.post("/api/register/cancel")
    assert r.status_code == 200
    assert r.json()["cancelled"] is False
    assert h.ctx.pending_tag_bind is not None

    h.tap(DASH_STICKER_UID)
    payload = h.wait_event("tag_bind_success")
    assert payload["device_id"] == device_id
    assert get_device(h, device_id).tag_hmac == uid_hmac_for(DASH_STICKER_UID)
    assert h.ctx.pending_tag_bind is None


# --- Plan 06: SQLite owner editing + cardless ("Pending Card") users ----------


def test_admin_assigns_owner_to_registered_user_then_card_login_shows_loan(e2e):
    """Plan 06 scenario 1: an admin-assigned loan greets a registered user.

    Admin assigns PM-100 to an already-registered user from the dashboard;
    the user taps their card, sees the device borrowed by "You", and tapping
    the device's sticker returns it — the SQLite loan is fully usable at the
    kiosk even though it never went through a kiosk borrow.
    """
    h = e2e()
    user_a_id = add_user(h, USER_A_CARD_UID, display_name="User A")
    device_id = add_device(
        h,
        name="Camera",
        pm_number="PM-100",
        locker_slot=1,
        tag_uid=USER_A_STICKER_UID,
    )

    # The dashboard owner edit is public and needs no Excel workbook: SQLite
    # is the primary source of truth for locker devices.
    r = h.client.post(
        "/api/dashboard/owner",
        json={"pm_number": "PM-100", "owner": "User A"},
    )
    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "pm_number": "PM-100",
        "owner": "User A",
        "locker": True,
    }

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.BORROWED
    assert device.current_borrower_id == user_a_id

    # User A taps their card: the admin-assigned loan is on it immediately.
    h.tap(USER_A_CARD_UID)
    login = h.wait_event("auth_success")
    assert login["user"]["id"] == user_a_id
    assert login["user"]["name"] == "User A"
    assert login["borrowed_count"] == 1

    devices = h.client.get("/api/devices").json()
    row = next(d for d in devices if d["id"] == device_id)
    assert row["status"] == "borrowed"
    assert row["borrower_name"] == "You"

    # Tapping PM-100's sticker returns the admin-assigned device.
    h.tap(USER_A_STICKER_UID)
    payload = h.wait_event("device_action")
    assert payload["action"] == "return"
    assert payload["success"] is True
    assert payload["device_id"] == device_id

    device = get_device(h, device_id)
    assert device.status == DeviceStatus.AVAILABLE
    assert device.current_borrower_id is None


def test_vacation_cardless_user_claims_assigned_device_on_self_register(e2e):
    """Plan 06 scenario 2: a cardless vacation user claims their row via a tap.

    Admin assigns PM-100 to "Colleague B", who has no user row yet — a cardless
    "Pending Card" row is created. When Colleague B returns, their name is on
    the kiosk register list, self-registration arms on that row, and tapping
    their physical card claims the SAME row (same id), so the assigned device
    is on their card the moment they log in.
    """
    h = e2e()
    device_id = add_device(
        h,
        name="Camera",
        pm_number="PM-100",
        locker_slot=1,
        tag_uid=COLLEAGUE_B_STICKER_UID,
    )

    # Admin assigns PM-100 to a colleague who is on vacation (no user row).
    r = h.client.post(
        "/api/dashboard/owner",
        json={"pm_number": "PM-100", "owner": "Colleague B"},
    )
    assert r.status_code == 200
    assert r.json()["owner"] == "Colleague B"
    assert r.json()["locker"] is True

    with h.db() as db:
        colleague_b = UserRepository.find_by_display_name(db, "Colleague B")
        assert colleague_b is not None
        assert colleague_b.uid_hmac is None
        assert colleague_b.encrypted_card_uid is None
        colleague_id = colleague_b.id
        device = DeviceRepository.find_by_id(db, device_id)
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == colleague_id

    # Back from vacation: the pending-card name is on the kiosk register list.
    names = h.client.get("/api/registrants").json()["names"]
    assert "Colleague B" in names

    r = h.client.post("/api/register", json={"name": "Colleague B"})
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert h.ctx.pending_registration is not None

    # Tapping the physical card claims the existing row — not a duplicate.
    h.tap(COLLEAGUE_B_CARD_UID)
    payload = h.wait_event("registration_success")
    assert payload["user"]["id"] == colleague_id
    assert payload["user"]["name"] == "Colleague B"
    assert h.ctx.pending_registration is None

    with h.db() as db:
        colleague_b = UserRepository.find_by_id(db, colleague_id)
        assert colleague_b.uid_hmac == uid_hmac_for(COLLEAGUE_B_CARD_UID)
        assert colleague_b.encrypted_card_uid is not None
        assert colleague_b.is_active is True
        device = DeviceRepository.find_by_id(db, device_id)
        assert device.current_borrower_id == colleague_id

    # Logging in with the claimed card shows the assigned device as "You".
    h.tap(COLLEAGUE_B_CARD_UID)
    login = h.wait_event("auth_success")
    assert login["user"]["id"] == colleague_id
    assert login["user"]["name"] == "Colleague B"
    assert login["borrowed_count"] == 1

    devices = h.client.get("/api/devices").json()
    row = next(d for d in devices if d["id"] == device_id)
    assert row["status"] == "borrowed"
    assert row["borrower_name"] == "You"
