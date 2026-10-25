# =============================================================================
# File: smart_locker/api/admin_routes.py
# Description: Kiosk 5-tap admin routes: admin session, manual and device
#              registration, slot/tag management, source sync, Excel export,
#              software update, Stop system, and Shut down.
# Project: smart_locker
# Notes: API layer. Every handler except the session start requires an admin
#        kiosk session; appliance calls are loopback-only. Host probes
#        (BASE_DIR, _SYSTEMD_RUN, _SYSTEMCTL, stop_system, appliance_shutdown)
#        are resolved through smart_locker.api.routes at call time so tests can
#        monkeypatch that module. Persistence goes through repositories and
#        services; no raw SQL lives here.
# =============================================================================

import logging
import subprocess
from types import ModuleType
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from sqlalchemy.orm import Session

import smart_locker.api.app_context as ctx_module
from config.settings import pending_bind_ttl_seconds
from smart_locker.api.app_context import (
    PendingRegistration,
    PendingTagBind,
    assign_pending_registration,
    assign_pending_tag_bind,
)
from smart_locker.api.deps import (
    _device_payload,
    _end_kiosk_session,
    _last_update_status,
    _pending_nfc_conflict,
    get_db,
    require_loopback,
    require_session,
)
from smart_locker.api.schemas import (
    RegisterDeviceRequest,
    RegisterRequest,
    SetOwnerRequest,
    SetSlotRequest,
)
from smart_locker.auth.session_manager import UserSession
from smart_locker.database.models import UserRole
from smart_locker.database.repositories import DeviceRepository
from smart_locker.services.appliance import ApplianceError, ApplianceUnavailable
from smart_locker.services.calibration import calibration_snapshot
from smart_locker.services.device_registration import (
    AlreadyRegistered,
    CatalogUnavailable as DeviceCatalogUnavailable,
    DeviceNotFound,
    DeviceRegistrationService,
    InvalidSlot,
    SourcePathNotConfigured,
    UnknownPm as DeviceUnknownPm,
    set_locker_slot,
)
from smart_locker.services.owner_edit import InvalidOwnerRequest, set_owner
from smart_locker.services.user_service import UserService
from smart_locker.sync import sync_status

logger = logging.getLogger(__name__)

router = APIRouter()


def _routes() -> ModuleType:
    """Return ``smart_locker.api.routes`` for monkeypatch-friendly lookups.

    Imported lazily because ``routes`` imports this module while mounting it.

    Returns:
        The aggregator module that owns ``BASE_DIR`` and the host probes.
    """
    import smart_locker.api.routes as routes_module

    return routes_module


def _require_admin(user_session: UserSession) -> None:
    """Refuse non-admin kiosk sessions.

    Args:
        user_session: The active kiosk session.

    Raises:
        HTTPException: 403 if the session user is not an admin.
    """
    if user_session.user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required.")


@router.get("/api/admin/devices")
def list_admin_devices(
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> list[dict[str, Any]]:
    """Every locker unit for the admin manage list (bind, unbind, slot).

    Unlike the kiosk ``GET /api/devices`` — which feeds the borrow/return
    grids — this feed includes rows with no sticker yet: binding one is
    what the list is for. Same record shape plus the internal ``id`` the
    bind-tag endpoints key on.

    Args:
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by
            ``require_session``).

    Returns:
        list[dict]: One dict per locker device, ordered by name.

    Raises:
        HTTPException: 403 if not admin.
    """
    _require_admin(user_session)
    today, warn_days = calibration_snapshot()
    return [
        _device_payload(d, today=today, warn_days=warn_days)
        for d in DeviceRepository.list_all(db)
    ]


@router.get("/api/admin/devices/registerable")
def list_registerable_devices(
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> list[dict[str, Any]]:
    """Excel catalog rows the kiosk Register Device screen can offer (admin).

    Every source row with a non-empty equipment id that is not already a
    locker device, sorted by name — the add-step picker filters this list.

    Args:
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by
            ``require_session``).

    Returns:
        list[dict]: ``pm_number``, ``name``, ``manufacturer``, ``model``
            per eligible row.

    Raises:
        HTTPException: 403 if not admin, 400 if the source path is unset,
            503 when the workbook is missing or unreadable.
    """
    _require_admin(user_session)

    try:
        return DeviceRegistrationService.list_registerable_devices(db)
    except SourcePathNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except DeviceCatalogUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.post("/api/admin/session")
def start_admin_session(
    overlay: bool = True,
    db: Session = Depends(get_db),
    _: None = Depends(require_loopback),
) -> dict[str, Any]:
    """Start a backend session for the admin panel (triggered by 5x clock tap).

    Kiosk-local only (loopback). The hidden admin panel on the kiosk UI allows
    physical-access admin control without an NFC card. This endpoint finds the
    first active admin user in the database and creates a real backend session
    so that subsequent API calls (borrow, return, sync, etc.) pass the
    ``require_session`` check.

    ``overlay=true`` (the default) blocks auto-intent on device tags while the
    admin panel is open. If a session is already active, only the overlay flag
    is updated (the logged-in user is not replaced). Overlay is not
    authentication; LAN callers are refused even when an admin row exists.

    Args:
        overlay: When True, device-tag taps do not borrow/return. Pass False
            after jumping to the kiosk Borrow/Return screens.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``{"success": True, "user": {"id", "name", "role"}}`` with the
              admin user whose session was created.

    Raises:
        HTTPException: 403 if not loopback, 503 if system not ready, 404 if
                       no active admin users exist in the database.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    admin_user = UserService.find_first_active_admin(db)
    if ctx_module.context.session_mgr.has_active_session:
        session = ctx_module.context.session_mgr.current_session
        user = session.user if session is not None else None
        if user is None:
            raise HTTPException(status_code=401, detail="No active session.")
        if user.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=403,
                detail="An active kiosk session is in progress.",
            )
        ctx_module.context.admin_overlay_open = overlay
        return {
            "success": True,
            "user": {
                "id": user.id,
                "name": user.display_name,
                "role": user.role.value,
            },
        }

    if admin_user is None:
        raise HTTPException(
            status_code=404,
            detail="No active admin users found. Enroll an admin card first.",
        )

    ctx_module.context.session_mgr.start_session(admin_user)
    ctx_module.context.admin_overlay_open = overlay
    logger.info("Admin panel session started for %s (id=%d)", admin_user.display_name, admin_user.id)

    return {
        "success": True,
        "user": {
            "id": admin_user.id,
            "name": admin_user.display_name,
            "role": admin_user.role.value,
        },
    }


@router.post("/api/admin/register")
def start_admin_registration(
    body: RegisterRequest,
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Begin admin-initiated manual registration for a user.

    Unlike the self-service ``POST /api/register``, this endpoint does NOT
    validate the name against the registrants table — the admin can register
    anyone with any name. It also does NOT reject the request when a session
    is active (the admin is already logged in). The NFC bridge loop will
    enroll the next card tap as a new user with the provided name.

    Use case: when someone's name is not in the source Excel and they
    cannot self-register, an admin uses the "Register User" button in the
    admin panel to manually enroll them.

    Args:
        body: Request body with the user's display name.
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "message": str}``.

    Raises:
        HTTPException: 503 if system not ready, 403 if caller is not admin.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    _require_admin(user_session)

    conflict = _pending_nfc_conflict()
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    assign_pending_tag_bind(ctx_module.context, None)
    assign_pending_registration(
        ctx_module.context,
        PendingRegistration(display_name=body.name.strip()),
    )
    logger.info(
        "Admin-initiated registration for '%s' by admin %s. Awaiting card tap.",
        body.name.strip(), user_session.user.display_name,
    )
    return {"success": True, "message": "Tap the new user's NFC card to complete registration."}


@router.post("/api/admin/devices/register")
def register_locker_device(
    body: RegisterDeviceRequest,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Create a locker row from Excel catalog (PM + slot) and arm NFC bind.

    Looks up the PM in ``device-list.xlsx``, copies catalog fields, assigns the
    chosen slot, then waits for the sticker tap (same window as bind-tag).

    Args:
        body: PM number and locker slot.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``success``, ``device_id``, ``name``, ``pm_number``,
            ``locker_slot``, ``expires_in``, ``message``.

    Raises:
        HTTPException: 503 if not ready / share down, 403 if not admin,
            400 if source path unset, 404 if PM unknown, 409 if PM already registered.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    _require_admin(user_session)

    conflict = _pending_nfc_conflict()
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    try:
        device = DeviceRegistrationService.register_and_commit(
            db, body.pm_number, body.locker_slot,
        )
    except SourcePathNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except DeviceCatalogUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except DeviceUnknownPm as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except AlreadyRegistered as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except InvalidSlot as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    assign_pending_tag_bind(
        ctx_module.context, PendingTagBind(device_id=device.id)
    )
    logger.info(
        "Locker device registered %s (pm=%s, slot=%s) by admin %s. Awaiting sticker.",
        device.name,
        device.pm_number,
        device.locker_slot,
        user_session.user.display_name,
    )
    return {
        "success": True,
        "device_id": device.id,
        "name": device.name,
        "pm_number": device.pm_number,
        "locker_slot": device.locker_slot,
        "expires_in": pending_bind_ttl_seconds(),
        "message": "Tap the sticker to bind it.",
    }


@router.post("/api/admin/devices/{device_id}/slot")
def set_device_slot(
    device_id: int,
    body: SetSlotRequest,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Move an existing locker device to a different (possibly shared) slot (admin).

    Args:
        device_id: Primary key of the locker device.
        body: New slot number.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "locker_slot": int}``.

    Raises:
        HTTPException: 403 if not admin, 404 if missing.
    """
    _require_admin(user_session)

    device = DeviceRepository.find_by_id(db, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    try:
        set_locker_slot(db, device, body.locker_slot)
    except InvalidSlot as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    logger.info(
        "Slot for %s (pm=%s) set to %s by admin %s.",
        device.name,
        device.pm_number,
        device.locker_slot,
        user_session.user.display_name,
    )
    return {"success": True, "locker_slot": device.locker_slot}


@router.post("/api/admin/devices/{device_id}/owner")
def set_device_owner(
    device_id: int,
    body: SetOwnerRequest,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Assign or clear the borrower / owner of a locker device (admin).

    Updates SQLite as the primary source of truth (creating a cardless
    user row if the named person has not registered their NFC card yet)
    and mirrors the Location cell to the catalog Excel workbook.

    Args:
        device_id: Primary key of the locker device.
        body: New owner display name, or blank / ``"Locker"`` to mark available.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``success``, ``device_id``, ``pm_number``, ``owner``,
              ``locker``, ``status``, ``borrower_name``.

    Raises:
        HTTPException: 403 if not admin, 404 if device missing, 400 if invalid.
    """
    from config.settings import SOURCE_EXCEL_PATH

    _require_admin(user_session)

    device = DeviceRepository.find_by_id(db, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    try:
        result = set_owner(
            db,
            SOURCE_EXCEL_PATH,
            device.pm_number,
            body.owner,
            performed_by_id=user_session.user.id,
        )
    except InvalidOwnerRequest as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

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

    db.refresh(device)
    return {
        "success": True,
        "device_id": device.id,
        "pm_number": result.pm_number,
        "owner": result.owner,
        "locker": result.locker,
        "status": device.status.value,
        "borrower_name": result.owner or None,
    }


@router.post("/api/admin/devices/{device_id}/bind-tag")
def start_device_tag_bind(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Start a 60s window to bind the next NFC insert to this device (admin).

    Does not create a device. The next sticker tap binds ``tag_hmac`` on this
    row (re-bind replaces). A work card or another device's tag fails the bind.

    Args:
        device_id: Primary key of the locker device to bind.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "expires_in": int, "message": str}``.

    Raises:
        HTTPException: 503 if system not ready, 403 if not admin, 404 if
            the device does not exist.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    _require_admin(user_session)

    device = DeviceRepository.find_by_id(db, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    conflict = _pending_nfc_conflict()
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    assign_pending_tag_bind(
        ctx_module.context, PendingTagBind(device_id=device_id)
    )
    logger.info(
        "Device tag bind started for %s (pm=%s) by admin %s. Awaiting sticker.",
        device.name,
        device.pm_number,
        user_session.user.display_name,
    )
    return {
        "success": True,
        "expires_in": pending_bind_ttl_seconds(),
        "message": "Tap the sticker to bind it.",
    }


@router.post("/api/admin/devices/{device_id}/unbind-tag")
def unbind_device_tag(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, bool]:
    """Clear the NFC sticker HMAC on a device (admin).

    Args:
        device_id: Primary key of the locker device to unbind.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True}``.

    Raises:
        HTTPException: 403 if not admin, 404 if the device does not exist.
    """
    _require_admin(user_session)

    device = DeviceRepository.find_by_id(db, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")

    DeviceRepository.unbind_tag(db, device)
    if ctx_module.context is not None:
        assign_pending_tag_bind(ctx_module.context, None)
    logger.info(
        "Unbound device tag for %s (pm=%s) by admin %s.",
        device.name,
        device.pm_number,
        user_session.user.display_name,
    )
    return {"success": True}


@router.delete("/api/admin/devices/{device_id}")
@router.post("/api/admin/devices/{device_id}/delete")
def delete_admin_device(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Permanently delete a registered locker device (admin).

    Removes the ``devices`` row from SQLite (freeing its slot and NFC tag
    for immediate reuse), cancels an armed pending tag bind aimed at the
    device, preserves borrow/return history via
    ``TransactionLog.device_pm_snapshot`` / ``device_name_snapshot``
    (``device_id`` is set to NULL; a currently borrowed unit logs a
    synthetic return with ``performed_by_id``), and best-effort updates the
    Excel ``Location`` cell (clearing it to ``""`` when available or
    preserving the borrower's display name when borrowed).

    Args:
        device_id: Primary key of the locker device to delete.
        db: Database session (injected by ``get_db``).
        user_session: The active admin session (injected by
            ``require_session``).

    Returns:
        dict: ``success``, ``deleted``, ``id``, ``device_id``,
            ``pm_number``, ``name``, ``locker_slot``.

    Raises:
        HTTPException: 403 if not admin, 404 if the device does not exist.
    """
    _require_admin(user_session)

    try:
        deleted = DeviceRegistrationService.delete_registered_device(
            db, device_id, performed_by_id=user_session.user.id
        )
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
        "Deleted registered device %s (id=%s, pm=%s) by admin %s.",
        deleted["name"],
        deleted["id"],
        deleted["pm_number"],
        user_session.user.display_name,
    )
    return {
        "success": True,
        "deleted": True,
        "id": deleted["id"],
        "device_id": deleted["id"],
        "pm_number": deleted["pm_number"],
        "name": deleted["name"],
        "locker_slot": deleted["locker_slot"],
    }


@router.post("/api/admin/sync-source")
def trigger_source_sync(
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Manually trigger source Excel import then Location write-back (admin only).

    Reads the device catalog spreadsheet and updates catalog fields on locker
    devices already in SQLite. After the import, locker locations are written
    back into Location. Only users with ADMIN role may invoke this.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: Import summary with ``imported``, ``updated``, ``unchanged``,
              and ``errors`` counts.

    Raises:
        HTTPException: 403 if not admin, 400 if source path not configured.
    """
    _require_admin(user_session)

    from config.settings import SOURCE_EXCEL_PATH
    if not SOURCE_EXCEL_PATH:
        raise HTTPException(status_code=400, detail="Source Excel path not configured.")

    from smart_locker.database.engine import get_engine
    from smart_locker.sync.scheduler import ImportInProgress, run_source_import_exclusive

    try:
        result = run_source_import_exclusive(
            get_engine(), SOURCE_EXCEL_PATH, trigger="manual"
        )
    except ImportInProgress as e:
        raise HTTPException(
            status_code=409, detail="A catalog import is already running."
        ) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Import failed: {e}") from e

    if result is None:
        raise HTTPException(status_code=400, detail="Source Excel file not found.")
    return {
        "success": True,
        "imported": result.imported,
        "updated": result.updated,
        "unchanged": result.unchanged,
        "errors": result.errors,
    }


@router.post("/api/admin/sync-preview")
def preview_source_sync(
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Preview the source import diff without writing anything (admin only).

    Runs the import in dry-run mode so the admin sees how many locker PMs
    would be updated, left unchanged, or skipped (not in the locker) before
    committing. Sync never inserts locker rows.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``imported`` (would-add), ``updated`` (would-change),
              ``unchanged``, ``skipped`` (non-locker), and ``errors`` counts.

    Raises:
        HTTPException: 403 if not admin, 400 if source path not configured.
    """
    _require_admin(user_session)

    from config.settings import SOURCE_EXCEL_PATH
    if not SOURCE_EXCEL_PATH:
        raise HTTPException(status_code=400, detail="Source Excel path not configured.")

    from smart_locker.database.engine import get_engine
    from smart_locker.sync.source_import import import_from_source_excel

    result = import_from_source_excel(get_engine(), SOURCE_EXCEL_PATH, dry_run=True)
    return {
        "preview": True,
        "imported": result.imported,
        "updated": result.updated,
        "unchanged": result.unchanged,
        "skipped": result.non_locker_skipped,
        "errors": result.errors,
    }


@router.get("/api/admin/sync-status")
def get_sync_status(
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Return the most recent source-import outcome (admin only).

    Powers the dashboard "last synced …" line. Reports when the last import
    ran, what triggered it (startup/interval/watch/manual), the
    per-category counts, and whether it succeeded. Includes ``at_local``
    and ``ago`` for the admin footer clock.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: The last-sync snapshot (``at`` is null if no import has run yet).

    Raises:
        HTTPException: 403 if not admin.
    """
    _require_admin(user_session)
    return sync_status.get()


@router.get("/api/admin/export-excel")
def export_excel(user_session: UserSession = Depends(require_session)) -> Response:
    """Download the full database as an Excel workbook (admin only).

    Generates a three-sheet ``.xlsx`` file (Devices, Transactions, Users) in
    memory and returns it as an HTTP file download. No file is written to disk,
    so there are no Windows file-locking issues.

    Args:
        user_session: The active admin session (injected by ``require_session``).

    Returns:
        Response: Binary ``.xlsx`` content with ``Content-Disposition: attachment``
                  header so the browser triggers a file download.

    Raises:
        HTTPException: 403 if the caller is not an admin.
    """
    _require_admin(user_session)

    from smart_locker.database.engine import get_engine
    from smart_locker.sync.excel_sync import export_to_excel_bytes

    xlsx_bytes = export_to_excel_bytes(get_engine())
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=smart_locker_data.xlsx"},
    )


# --- Software update (admin only) -------------------------------------------

def _deployed_version() -> str:
    """Read the deployed version marker written by update.sh (best-effort).

    ``read_text`` raises ``FileNotFoundError`` (an ``OSError``) when the marker
    is absent — e.g. a dev checkout that was never deployed — so no separate
    existence check is needed.

    Returns:
        The trimmed version string, or ``"unknown"``.
    """
    try:
        return (_routes().BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


@router.get("/api/admin/update-status")
def get_update_status(
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Return the last/in-progress software-update outcome (admin only).

    Reads the small JSON marker that ``deploy/install/update.sh`` writes to
    ``logs/update-status.json`` so the admin panel can show update progress and
    the result (success / rolled_back / failed) without any SSH access.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{state, message, version, at, current_version}`` — ``state`` is
              ``idle`` when no update has ever run.

    Raises:
        HTTPException: 403 if not admin.
    """
    _require_admin(user_session)

    current = _deployed_version()
    data = _last_update_status(_routes().BASE_DIR)
    if not data:
        # Missing marker (no update has ever run) or an unreadable/corrupt one →
        # report idle either way; the panel just shows "no update yet".
        return {"state": "idle", "message": "No update has run yet.",
                "version": current, "at": None, "current_version": current}
    data["current_version"] = current
    return data


@router.post("/api/admin/update")
def trigger_update(
    _: None = Depends(require_loopback),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Launch the safe software-update script out-of-process (admin only).

    Backs the admin-panel "Software Update" button. The update itself is applied by
    ``deploy/install/update.sh``, which finds ``smart_locker_update.zip`` (or a legacy
    ``locker-updates/`` tree) on a USB drive, the mounted SMB/CIFS share
    (``/mnt/locker``), or ``$APP_DIR``, extracts it to a clean staging directory,
    snapshots the DB + code, syncs updated files, merges any new ``SMART_LOCKER_*``
    keys from ``.env.example`` into ``.env``, runs ``scripts.migrate_db``, restarts
    the service, health-checks, and AUTO-ROLLS-BACK on failure — so a bad update
    self-reverts on a box no one is standing next to.

    The script restarts the very systemd service that hosts this request, so it
    must run in its OWN cgroup; we launch it as a transient ``systemd-run`` unit
    so the restart cannot kill the updater mid-apply. On a non-Pi/dev host (no
    ``systemd-run``, or the script is absent) this returns 503 with a clear
    message rather than pretending to update.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"started": True, "message": ...}`` once the updater is launched.

    Raises:
        HTTPException: 403 if not admin; 503 if updates aren't runnable here;
                       500 if the updater unit could not be launched.
    """
    _require_admin(user_session)

    routes_module = _routes()
    script = routes_module.BASE_DIR / "deploy" / "install" / "update.sh"
    if not script.exists():
        raise HTTPException(status_code=503, detail="Update script not found on this host.")
    if routes_module._SYSTEMD_RUN is None:
        raise HTTPException(
            status_code=503,
            detail="Software updates run on the Raspberry Pi appliance only.",
        )

    # Run in a transient unit so update.sh survives the service restart it
    # triggers. Every argument is fixed and space-free so the sudoers rule can
    # whitelist this exact command (no wildcard → no privilege-escalation gap).
    cmd = [
        "sudo", "-n", "systemd-run", "--collect",
        "--unit=smart-locker-update",
        "/bin/bash", str(script),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=15)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        detail = (getattr(e, "stderr", "") or str(e)).strip()
        logger.error("Failed to launch update unit: %s", detail)
        raise HTTPException(status_code=500, detail=f"Could not start update: {detail}") from e

    logger.info("Software update launched by admin %s.", user_session.user.display_name)
    return {"started": True, "message": "Update started. The kiosk will restart briefly."}


@router.post("/api/admin/exit-kiosk", include_in_schema=False)
@router.post("/api/admin/stop-system")
def admin_stop_system(
    background_tasks: BackgroundTasks,
    _: None = Depends(require_loopback),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Stop the whole locker system (admin only): Chromium, then the service.

    The reply goes out first; a background task then SIGTERMs the kiosk
    browser and runs ``sudo -n /usr/bin/systemctl stop smart-locker``. An
    explicit ``systemctl stop`` stays stopped — ``Restart=always`` does not
    bring the service back, and nothing runs until the next boot. On a
    Windows/dev host (no systemctl) this returns 503.

    ``/api/admin/exit-kiosk`` is kept as an alias so a cached older kiosk
    page still works after an update.

    Args:
        background_tasks: FastAPI post-response task runner.
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"ok": True, "message": ...}`` — the stop then follows.

    Raises:
        HTTPException: 403 if not admin; 503 if systemd is absent.
    """
    _require_admin(user_session)
    routes_module = _routes()
    if routes_module._SYSTEMCTL is None:
        raise HTTPException(
            status_code=503,
            detail="Stop system runs on the Raspberry Pi appliance only.",
        )
    background_tasks.add_task(routes_module.stop_system)
    _end_kiosk_session()
    logger.info(
        "System stop requested by admin %s.", user_session.user.display_name
    )
    return {"ok": True, "message": "Stopping the locker system."}


@router.post("/api/admin/shutdown")
def admin_shutdown(
    _: None = Depends(require_loopback),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Power off the Raspberry Pi (admin only).

    Runs ``sudo -n /usr/bin/systemctl poweroff``. On a Windows/dev host this
    returns 503. A missing sudoers rule returns 500 with a hint to run
    ``apply-sudoers.sh``.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"ok": True, "message": ...}`` once poweroff has been requested.

    Raises:
        HTTPException: 403 if not admin; 503 if systemd is absent; 500 if
                       sudo/systemctl refused.
    """
    _require_admin(user_session)
    try:
        _routes().appliance_shutdown()
    except ApplianceUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ApplianceError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    logger.info("Appliance shutdown started by admin %s.", user_session.user.display_name)
    return {"ok": True, "message": "Shutting down."}
