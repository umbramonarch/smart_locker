# =============================================================================
# File: smart_locker/api/dashboard_routes.py
# Description: Public network-dashboard routes: kiosk display snapshot,
#              Excel inventory, locker devices and slot changes, owners,
#              tag bind/unbind, transaction history, and user
#              management / enrollment.
# Project: smart_locker
# Notes: API layer. All /api/dashboard/ endpoints are public (GETs and POSTs);
#        NFC binds keep their reader-conflict checks. Persistence goes through
#        repositories and services; no raw SQL lives here.
# =============================================================================

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import smart_locker.api.app_context as ctx_module
from config.settings import pending_bind_ttl_seconds
from smart_locker.api.app_context import (
    REGISTRATION_TIMEOUT_SECONDS,
    PendingRegistration,
    PendingTagBind,
    assign_pending_registration,
    assign_pending_tag_bind,
    pending_state_lock,
)
from smart_locker.api.deps import (
    _device_payload,
    _end_kiosk_session,
    _kiosk_display_snapshot,
    _pending_nfc_conflict,
    get_db,
)
from smart_locker.api.schemas import (
    DashboardSlotBody,
    OwnerEditBody,
    SetSlotRequest,
    TagActionBody,
    UserDeleteBody,
    UserRegisterBody,
    UserRenameBody,
    UserRoleBody,
)
from smart_locker.database.repositories import DeviceRepository, TransactionRepository
from smart_locker.domain.identifiers import pm_match_key
from smart_locker.services.calibration import (
    calibration_fields,
    calibration_snapshot,
)
from smart_locker.services.device_registration import (
    DeviceNotFound,
    DeviceRegistrationService,
    InvalidSlot,
    set_locker_slot,
)
from smart_locker.services.owner_edit import (
    CatalogUnavailable,
    InvalidOwnerRequest,
    LockerOwned,
    UnknownPm,
    owner_choices,
    set_owner,
)
from smart_locker.services.user_service import (
    ActiveLoanExists,
    DuplicateDisplayName,
    InvalidDisplayName,
    InvalidReassignTarget,
    LastActiveAdmin,
    UserNotFound,
    UserService,
)
from smart_locker.sync.inventory_reader import InventoryReadError, read_inventory

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/dashboard/display")
def dashboard_display() -> dict[str, Any]:
    """Public snapshot of what the kiosk is showing.

    Returns:
        dict: ``screen`` id, human ``label``, and ``occupied`` (session
            active, without naming the user).
    """
    return _kiosk_display_snapshot()


@router.get("/api/dashboard/inventory")
def dashboard_inventory(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """Public company catalog from the live Excel file with SQLite locker overlay.

    Share down or an unreadable workbook is HTTP 503 so the Inventory tab
    can error while the Locker tab still uses ``/api/dashboard/devices``.
    ``in_locker`` marks PMs that have a SQLite locker row, and their
    ``location`` is overlaid from live SQLite borrower/available state.

    Args:
        db: Active database session (injected by ``get_db``).

    Returns:
        list[dict]: One dict per Excel PM row.

    Raises:
        HTTPException: 503 when the catalog path is empty or unreadable.
    """
    from config.settings import SOURCE_EXCEL_PATH

    if not SOURCE_EXCEL_PATH:
        raise HTTPException(
            status_code=503, detail="Catalog Excel is not configured."
        )
    try:
        rows = read_inventory(SOURCE_EXCEL_PATH)
    except InventoryReadError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    locker_keys = DeviceRepository.get_all_registered_pms(db)
    locker_locations = DeviceRepository.get_locker_location_map(db)
    today, warn_days = calibration_snapshot()
    return [
        {
            "pm_number": r.pm_number,
            "name": r.name,
            "manufacturer": r.manufacturer,
            "model": r.model,
            "serial_number": r.serial_number,
            "location": locker_locations.get(
                pm_match_key(r.pm_number), r.location
            ),
            "calibration_due": r.calibration_due,
            **calibration_fields(
                r.calibration_due, today=today, warn_days=warn_days
            ),
            "in_locker": pm_match_key(r.pm_number) in locker_keys,
        }
        for r in rows
    ]


@router.get("/api/dashboard/devices")
def dashboard_devices(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """Public locker inventory for the dashboard Locker tab.

    SQLite devices only (admin-registered locker rows). Unlike
    the kiosk ``GET /api/devices`` endpoint, this requires no active session.
    Devices are sorted by locker slot then name.

    Args:
        db: Active database session (injected by ``get_db``).

    Returns:
        list[dict]: One dict per locker device with ``id``, status
                    fields, and ``has_tag`` (bool). ``id`` lets the
                    dashboard address slot changes on a device just like
                    ``GET /api/dashboard/users`` does for users;
                    sensitive fields (image paths, ``tag_hmac``) are
                    still excluded.
    """
    devices = DeviceRepository.list_for_dashboard(db)
    today, warn_days = calibration_snapshot()
    return [
        _device_payload(
            d,
            include_image_path=False,
            today=today,
            warn_days=warn_days,
        )
        for d in devices
    ]


@router.post("/api/dashboard/devices/{device_id}/slot")
def dashboard_set_device_slot(
    device_id: int,
    body: SetSlotRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Change one locker device's physical slot (public dashboard).

    Id-keyed twin of the admin slot endpoint, minus the kiosk session:
    the dashboard Locker tab addresses rows by the ``id`` that
    ``GET /api/dashboard/devices`` returns. Slots are shared, so only
    the cabinet number changes — status, tag, and history stay put.

    Args:
        device_id: Primary key of the locker device.
        body: New slot number (1..MAX_LOCKER_SLOT).
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``pm_number``, ``locker_slot``.

    Raises:
        HTTPException: 404 unknown device id; 422 slot out of range.
    """
    device = DeviceRepository.find_by_id(db, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    try:
        set_locker_slot(db, device, body.locker_slot)
    except InvalidSlot as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    logger.info(
        "Dashboard set slot for %s (pm=%s) to %s.",
        device.name,
        device.pm_number,
        device.locker_slot,
    )
    return {
        "ok": True,
        "id": device.id,
        "pm_number": device.pm_number,
        "locker_slot": device.locker_slot,
    }


@router.post("/api/dashboard/slot")
def dashboard_set_slot_by_pm(
    body: DashboardSlotBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Change one locker device's physical slot by PM number (public).

    PM-keyed form of ``POST /api/dashboard/devices/{device_id}/slot``
    for dashboard payloads that know the PM but not the internal id.
    Same shared-slot semantics, validation, and ceiling.

    Args:
        body: PM number and new slot number (1..MAX_LOCKER_SLOT).
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``pm_number``, ``locker_slot``.

    Raises:
        HTTPException: 400 blank PM; 404 unknown PM; 422 slot out
            of range.
    """
    pm = body.pm_number.strip()
    if not pm:
        raise HTTPException(status_code=400, detail="PM number is required.")
    device = DeviceRepository.find_by_pm(db, pm)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    try:
        set_locker_slot(db, device, body.locker_slot)
    except InvalidSlot as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    logger.info(
        "Dashboard set slot for %s (pm=%s) to %s.",
        device.name,
        device.pm_number,
        device.locker_slot,
    )
    return {
        "ok": True,
        "id": device.id,
        "pm_number": device.pm_number,
        "locker_slot": device.locker_slot,
    }


@router.delete("/api/dashboard/devices/{device_id}")
@router.post("/api/dashboard/devices/{device_id}/delete")
def dashboard_delete_device(
    device_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Permanently delete a registered locker device (public dashboard).

    Id-keyed twin of the kiosk admin delete, minus the kiosk session.
    Removes the ``devices`` row from SQLite (freeing its slot and NFC tag
    for immediate reuse), cancels an armed pending tag bind aimed at the
    device, preserves borrow/return history via
    ``TransactionLog.device_pm_snapshot`` / ``device_name_snapshot``
    (``device_id`` is set to NULL; a currently borrowed unit logs a
    synthetic return), and best-effort updates the Excel ``Location`` cell
    (clearing it to ``""`` when available or preserving the borrower's
    display name when borrowed).

    Args:
        device_id: Primary key of the locker device to delete.
        db: Database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``deleted``, ``id``, ``device_id``, ``pm_number``,
            ``name``, ``locker_slot``.

    Raises:
        HTTPException: 404 if the device does not exist.
    """
    try:
        deleted = DeviceRegistrationService.delete_registered_device(db, device_id)
    except DeviceNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    if ctx_module.context is not None:
        ctx_module.context.broadcast_sse(
            {
                "event": "device_updated",
                "device_id": deleted["id"],
                "pm_number": deleted["pm_number"],
                "status": "deleted",
                "owner": "",
                "deleted": True,
            }
        )
    logger.info(
        "Dashboard deleted registered device %s (id=%s, pm=%s).",
        deleted["name"],
        deleted["id"],
        deleted["pm_number"],
    )
    return {
        "ok": True,
        "deleted": True,
        "id": deleted["id"],
        "device_id": deleted["id"],
        "pm_number": deleted["pm_number"],
        "name": deleted["name"],
        "locker_slot": deleted["locker_slot"],
    }


@router.get("/api/dashboard/owners")
def dashboard_owners(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Names for the owner-edit dropdown (public).

    Combines the in-locker token, registered users, and registrant names
    so the Inventory owner dialog can offer the same list plus free text.

    Args:
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``names`` (list of strings) and ``in_locker_token``.
    """
    from config.settings import in_locker_token

    return {
        "names": owner_choices(db),
        "in_locker_token": in_locker_token(),
    }


@router.post("/api/dashboard/owner")
def dashboard_set_owner(
    body: OwnerEditBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Change owner for a locker or non-locker PM (public).

    Locker PMs are updated in SQLite first (creating a cardless user if
    needed and logging borrow/return transactions) and mirrored to the
    catalog Excel Location cell. Non-locker PMs write directly to Excel.

    Args:
        body: PM number and new owner text.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``pm_number``, ``owner``, ``locker``.

    Raises:
        HTTPException: 400 empty PM or invalid owner; 404 PM not in Excel;
                       503 share down (for non-locker PMs).
    """
    from config.settings import SOURCE_EXCEL_PATH

    try:
        result = set_owner(db, SOURCE_EXCEL_PATH, body.pm_number, body.owner)
    except InvalidOwnerRequest as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except UnknownPm as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except LockerOwned as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except CatalogUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e

    if result.locker and ctx_module.context is not None:
        ctx_module.context.broadcast_sse(
            {
                "event": "device_updated",
                "device_id": result.device_id,
                "pm_number": result.pm_number,
                "status": result.status,
                "owner": result.owner,
            }
        )
    return {
        "ok": True,
        "pm_number": result.pm_number,
        "owner": result.owner,
        "locker": result.locker,
    }


@router.post("/api/dashboard/bind-tag")
def dashboard_bind_tag(
    body: TagActionBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Arm a 60s NFC bind window for one locker PM.

    Public, but does not create a kiosk admin session. Refuses while a
    kiosk user is logged in or a non-expired bind/registration already owns
    the reader. Does not drop an in-progress kiosk enroll.

    Args:
        body: PM number of an existing locker device.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``pm_number``, ``name``.

    Raises:
        HTTPException: 503 if not ready; 409 if a session or pending window
            is active; 404 if the PM is not a locker device.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    if ctx_module.context.session_mgr.has_active_session:
        raise HTTPException(
            status_code=409,
            detail="A kiosk session is active. Bind from the kiosk or end the session.",
        )

    conflict = _pending_nfc_conflict()
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    pm = body.pm_number.strip()
    device = DeviceRepository.find_by_pm(db, pm)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    assign_pending_tag_bind(
        ctx_module.context,
        PendingTagBind(device_id=device.id, from_dashboard=True),
    )
    logger.info(
        "Dashboard tag bind armed for %s (pm=%s). Awaiting sticker at kiosk.",
        device.name,
        device.pm_number,
    )
    return {
        "ok": True,
        "pm_number": device.pm_number,
        "name": device.name,
        "expires_in": pending_bind_ttl_seconds(),
        "message": "Tap the sticker on the kiosk.",
    }


@router.post("/api/dashboard/unbind-tag")
def dashboard_unbind_tag(
    body: TagActionBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Clear the NFC sticker HMAC on one locker PM.

    Public. Also clears an armed bind window so the next tap is not re-bound.

    Args:
        body: PM number of an existing locker device.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``pm_number``.

    Raises:
        HTTPException: 404 if the PM is not a locker device.
    """
    pm = body.pm_number.strip()
    device = DeviceRepository.find_by_pm(db, pm)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    DeviceRepository.unbind_tag(db, device)
    if ctx_module.context is not None:
        assign_pending_tag_bind(ctx_module.context, None)
    logger.info(
        "Dashboard unbound device tag for %s (pm=%s).",
        device.name,
        device.pm_number,
    )
    return {"ok": True, "pm_number": device.pm_number}


@router.get("/api/dashboard/transactions")
def dashboard_transactions(
    db: Session = Depends(get_db),
    limit: int = Query(default=500, ge=1, le=1000),
) -> list[dict[str, Any]]:
    """Transaction history for the network dashboard (public).

    Returns the most recent borrow/return transactions in reverse
    chronological order.

    Args:
        db: Active database session (injected by ``get_db``).
        limit: Maximum number of transactions to return (1-1000,
            default 500).

    Returns:
        list[dict]: One dict per transaction with timestamp, user, device,
                    PM number, type, performed-by (for admin returns), and
                    notes.
    """
    transactions = TransactionRepository.get_recent_with_relations(db, limit=limit)

    result = []
    for t in transactions:
        result.append({
            "timestamp": t.timestamp.strftime("%Y-%m-%d %H:%M:%S") if t.timestamp else None,
            "user_name": t.user.display_name if t.user else (t.user_name_snapshot or ""),
            "pm_number": t.device.pm_number if t.device else (t.device_pm_snapshot or ""),
            "device_name": t.device.name if t.device else (t.device_name_snapshot or ""),
            "transaction_type": t.transaction_type.value,
            "performed_by": t.performed_by.display_name if t.performed_by else "",
            "notes": t.notes,
        })

    return result


@router.get("/api/dashboard/users")
def dashboard_users(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """Registered-users list for the network dashboard (public).

    Returns all registered users with their role, registration date, card
    enrollment status, and active loan count. Sensitive fields (uid_hmac,
    encrypted_card_uid) are never included.

    Args:
        db: Active database session (injected by ``get_db``).

    Returns:
        list[dict]: One dict per user with id, display name, role, active
                    status, registration timestamp, has_card, and
                    borrowed_count.
    """
    users = UserService.list_users_for_admin(db)
    borrowed_counts = DeviceRepository.count_borrowed_by_users(db)

    result = []
    for u in users:
        result.append({
            "id": u.id,
            "display_name": u.display_name,
            "role": u.role.value,
            "is_active": u.is_active,
            "registered_at": u.created_at.strftime("%Y-%m-%d %H:%M:%S") if u.created_at else None,
            "has_card": bool(u.uid_hmac is not None),
            "borrowed_count": borrowed_counts.get(u.id, 0),
        })

    return result


@router.post("/api/dashboard/users/{user_id}/name")
def dashboard_rename_user(
    user_id: int,
    body: UserRenameBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Rename one registered user (public dashboard).

    Only the display name changes — role, card, and active flag are never
    touched. SQLite commits before Location write-back is scheduled so a
    workbook outage cannot fail the rename; a borrowed unit's Location cell
    picks up the new name on the next scheduled write.

    Args:
        user_id: Primary key of the user.
        body: New display name (trimmed; 1..100 chars).
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``display_name``.

    Raises:
        HTTPException: 422 empty/over-100 name; 404 unknown id; 409 duplicate
            (case-insensitive) name held by another user.
    """
    try:
        name = UserService.rename_user(db, user_id, body.display_name)
    except InvalidDisplayName as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except UserNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except DuplicateDisplayName as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    # A live kiosk session caches the user row — update only the label, after
    # commit. No logout, no privilege change.
    ctx = ctx_module.context
    if ctx is not None:
        active = ctx.session_mgr.current_session
        if active is not None and active.user.id == user_id:
            active.user.display_name = name

    logger.info("Dashboard renamed user id=%d to '%s'.", user_id, name)
    return {"ok": True, "id": user_id, "display_name": name}


@router.post("/api/dashboard/users/{user_id}/role")
def dashboard_set_user_role(
    user_id: int,
    body: UserRoleBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Change one registered user's role (public dashboard).

    Only ``role`` changes — display name, card, active flag, loans, and
    history are never touched. Setting the role the user already has is a
    no-op 200. Demoting the last ACTIVE admin is refused so the locker
    always keeps someone who can open the admin panel.

    Args:
        user_id: Primary key of the user.
        body: New role — ``"admin"`` or ``"user"``.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``role``.

    Raises:
        HTTPException: 422 role not admin/user; 404 unknown id; 409 last
            active admin demotion.
    """
    role = body.role

    try:
        changed = UserService.set_user_role(db, user_id, role)
    except UserNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except LastActiveAdmin as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if not changed:
        return {"ok": True, "id": user_id, "role": role.value}

    # An active kiosk session caches the user's role — end it so stale
    # privileges (or a stale overlay/bind arm) cannot outlive the change.
    # A session belonging to a different user is untouched.
    ctx = ctx_module.context
    if ctx is not None:
        active = ctx.session_mgr.current_session
        if active is not None and active.user.id == user_id:
            _end_kiosk_session(sse_reason="role_changed")

    logger.info("Dashboard set role user id=%d -> %s.", user_id, role.value)
    return {"ok": True, "id": user_id, "role": role.value}


@router.post("/api/dashboard/users/{user_id}/remove")
def dashboard_remove_user(
    user_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Soft-remove one registered user (public dashboard).

    Sets ``is_active=False`` only — card, history, and every SQL row are
    preserved, so audit trails and loan records stay intact. Refused when the
    user is the last active admin (someone must keep admin access) or holds a
    borrowed unit (return first). Already-inactive is an idempotent 200.

    Args:
        user_id: Primary key of the user.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``removed``.

    Raises:
        HTTPException: 404 unknown id; 409 last active admin or outstanding
            borrowed device.
    """
    try:
        changed = UserService.deactivate_user(db, user_id)
    except UserNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except (LastActiveAdmin, ActiveLoanExists) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if not changed:
        return {"ok": True, "id": user_id, "removed": True}

    # Cut the removed user's live kiosk session; a different user's is left.
    ctx = ctx_module.context
    if ctx is not None:
        active = ctx.session_mgr.current_session
        if active is not None and active.user.id == user_id:
            _end_kiosk_session(sse_reason="user_removed")

    logger.info("Dashboard removed user id=%d.", user_id)
    return {"ok": True, "id": user_id, "removed": True}


@router.post("/api/dashboard/users/{user_id}/reactivate")
def dashboard_reactivate_user(
    user_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Reactivate one soft-removed user (public dashboard).

    Sets ``is_active=True`` unless another active user already holds the same
    display name. Already-active is an idempotent 200.

    Args:
        user_id: Primary key of the user.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``reactivated``, ``is_active``.

    Raises:
        HTTPException: 404 unknown id; 409 duplicate active display name.
    """
    try:
        changed = UserService.reactivate_user(db, user_id)
    except UserNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except DuplicateDisplayName as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    if changed:
        logger.info("Dashboard reactivated user id=%d.", user_id)
    return {
        "ok": True,
        "id": user_id,
        "reactivated": changed,
        "is_active": True,
    }


def _apply_user_delete_context_effects(
    user_id: int, outcome: dict[str, Any]
) -> None:
    """Update live kiosk session, pending registration, and SSE after delete.

    A matching dashboard-armed registration window (same display name, no
    reassignment target) is cancelled and its pollable enrollment status is
    flipped to ``cancelled`` so the dashboard stops offering the window.
    """
    ctx = ctx_module.context
    if ctx is None:
        return

    active = ctx.session_mgr.current_session
    if active is not None and active.user.id == user_id:
        _end_kiosk_session(sse_reason="user_deleted")

    with pending_state_lock:
        pending = ctx.pending_registration
        if (
            pending is not None
            and pending.display_name.lower()
            == outcome["display_name"].lower()
            and outcome["reassigned_to_user_id"] is None
        ):
            assign_pending_registration(ctx, None)
            if pending.from_dashboard and pending.enrollment_id:
                ctx.dashboard_enrollment_status = {
                    "enrollment_id": pending.enrollment_id,
                    "state": "cancelled",
                    "message": "Registration cancelled.",
                }

    for dev_info in outcome["affected_devices"]:
        ctx.broadcast_sse(
            {
                "event": "device_updated",
                "device_id": dev_info["device_id"],
                "pm_number": dev_info["pm_number"],
                "status": dev_info["status"],
                "owner": dev_info["owner"],
            }
        )


@router.delete("/api/dashboard/users/{user_id}")
@router.post("/api/dashboard/users/{user_id}/delete")
def dashboard_delete_user(
    user_id: int,
    body: UserDeleteBody | None = Body(default=None),
    reassign_to_user_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Permanently delete one user row (public dashboard).

    Merges loans and transaction history into an explicit or duplicate-name
    surviving user when present, or returns borrowed devices to the locker
    and snapshots the user's display name on transaction logs before deleting
    the ``users`` row.

    Args:
        user_id: Primary key of the user to delete.
        body: Optional JSON body carrying ``reassign_to_user_id``.
        reassign_to_user_id: Optional query parameter fallback for target ID.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``id``, ``deleted``, ``reassigned_to_user_id``.

    Raises:
        HTTPException: 400 invalid reassignment target; 404 unknown user or
            target; 409 last active admin.
    """
    target_id = (
        body.reassign_to_user_id
        if (body is not None and body.reassign_to_user_id is not None)
        else reassign_to_user_id
    )
    try:
        outcome = UserService.delete_user_permanently(
            db, user_id, reassign_to_user_id=target_id
        )
    except UserNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except LastActiveAdmin as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except InvalidReassignTarget as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    _apply_user_delete_context_effects(user_id, outcome)
    logger.info(
        "Dashboard permanently deleted user id=%d ('%s', reassigned_to=%s).",
        user_id,
        outcome["display_name"],
        outcome["reassigned_to_user_id"],
    )
    return {
        "ok": True,
        "id": user_id,
        "deleted": True,
        "reassigned_to_user_id": outcome["reassigned_to_user_id"],
    }


@router.post("/api/dashboard/users/register")
def dashboard_arm_user_registration(
    body: UserRegisterBody,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Arm a 60 s physical-card enrollment window from the dashboard.

    No user row is created here — a real work card must be tapped on the
    locker's own reader within the window. The opaque ``enrollment_id`` is
    the public status/cancel token for exactly this window.

    Args:
        body: Display name (trimmed; 1..100 chars).
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``ok``, ``enrollment_id``, ``expires_in``.

    Raises:
        HTTPException: 422 invalid/duplicate-able name shape; 409 on a live
            kiosk session or any pending NFC window; 503 context absent.
    """
    try:
        name = UserService.validate_new_user_display_name(db, body.display_name)
    except InvalidDisplayName as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except DuplicateDisplayName as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    ctx = ctx_module.context
    if ctx is None:
        raise HTTPException(status_code=503, detail="System not ready.")
    if ctx.session_mgr.has_active_session:
        raise HTTPException(
            status_code=409,
            detail="A kiosk session is active — end it first.",
        )

    token = uuid.uuid4().hex
    with pending_state_lock:
        # Same gate as dashboard binds: no arming while another NFC window
        # or an unexpired pending exists.
        conflict = _pending_nfc_conflict()
        if conflict is not None:
            raise HTTPException(status_code=409, detail=conflict)
        assign_pending_registration(
            ctx,
            PendingRegistration(
                display_name=name,
                from_dashboard=True,
                enrollment_id=token,
            ),
        )
        ctx.dashboard_enrollment_status = {
            "enrollment_id": token,
            "state": "pending",
            "message": "Tap the new work card on the locker reader.",
        }

    logger.info("Dashboard-armed user registration for '%s'.", name)
    return {
        "ok": True,
        "enrollment_id": token,
        "expires_in": REGISTRATION_TIMEOUT_SECONDS,
    }


@router.get("/api/dashboard/users/register/{token}")
def dashboard_registration_status(token: str) -> dict[str, Any]:
    """Poll a dashboard-armed enrollment window by its opaque token.

    Args:
        token: The ``enrollment_id`` returned by the arm POST.

    Returns:
        dict: ``state`` (pending/success/failed/cancelled), ``message``,
              ``user_id`` when enrolled. An expired pending window is
              reported as failed and cleared — only its own matching window.

    Raises:
        HTTPException: 503 context absent; 404 unknown or superseded token.
    """
    ctx = ctx_module.context
    if ctx is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    with pending_state_lock:
        pending = ctx.pending_registration
        if (
            pending is not None
            and pending.from_dashboard
            and pending.enrollment_id == token
        ):
            if pending.is_expired:
                assign_pending_registration(ctx, None)
                ctx.dashboard_enrollment_status = {
                    "enrollment_id": token,
                    "state": "failed",
                    "message": "Registration timed out.",
                }
            else:
                return {
                    "enrollment_id": token,
                    "state": "pending",
                    "message": "Tap the new work card on the locker reader.",
                }
        status = ctx.dashboard_enrollment_status
        if status is None or status.get("enrollment_id") != token:
            raise HTTPException(status_code=404, detail="Unknown enrollment token.")
        return dict(status)


@router.post("/api/dashboard/users/register/{token}/cancel")
def dashboard_registration_cancel(token: str) -> dict[str, Any]:
    """Cancel a dashboard-armed enrollment window by its token.

    Only clears the window that carries exactly this token — a newer window
    or a kiosk-armed pending is never cancelled by it. A finished window
    returns its final state (idempotent).

    Args:
        token: The ``enrollment_id`` returned by the arm POST.

    Returns:
        dict: current ``state`` of the addressed window.

    Raises:
        HTTPException: 503 context absent; 404 unknown or newer token.
    """
    ctx = ctx_module.context
    if ctx is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    with pending_state_lock:
        pending = ctx.pending_registration
        if (
            pending is not None
            and pending.from_dashboard
            and pending.enrollment_id == token
        ):
            assign_pending_registration(ctx, None)
            ctx.dashboard_enrollment_status = {
                "enrollment_id": token,
                "state": "cancelled",
                "message": "Registration cancelled.",
            }
            return {
                "enrollment_id": token,
                "state": "cancelled",
                "message": "Registration cancelled.",
            }
        status = ctx.dashboard_enrollment_status
        if status is None or status.get("enrollment_id") != token:
            raise HTTPException(status_code=404, detail="Unknown enrollment token.")
        return dict(status)
