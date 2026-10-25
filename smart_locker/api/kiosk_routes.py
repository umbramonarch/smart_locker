# =============================================================================
# File: smart_locker/api/kiosk_routes.py
# Description: Kiosk-facing routes: SSE stream, session state, device
#              borrow/return/transfer, self-registration, registrant list,
#              and the kiosk screen heartbeat.
# Project: smart_locker
# Notes: API layer. Session mutations require an active session AND a loopback
#        client. SSE at /api/events is kiosk-loopback only. Persistence goes
#        through repositories and services; no raw SQL lives here.
# =============================================================================

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

import smart_locker.api.app_context as ctx_module
from smart_locker.api.app_context import (
    PendingRegistration,
    assign_pending_registration,
    assign_pending_tag_bind,
    pending_state_lock,
)
from smart_locker.api.deps import (
    _device_payload,
    _end_kiosk_session,
    _normalize_kiosk_screen,
    _pending_nfc_conflict,
    get_db,
    require_loopback,
    require_session,
)
from smart_locker.api.schemas import KioskDisplayBody, RegisterRequest
from smart_locker.auth.session_manager import UserSession
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    UserRepository,
)
from smart_locker.services.calibration import calibration_snapshot
from smart_locker.services.locker_service import LockerService
from smart_locker.services.user_service import UserService

logger = logging.getLogger(__name__)

router = APIRouter()


# --- SSE Event Stream -------------------------------------------------------

@router.get("/api/events")
async def sse_events(_: None = Depends(require_loopback)) -> StreamingResponse:
    """Server-Sent Events stream for NFC and session events.

    Loopback only (kiosk Chromium). A LAN EventSource must not observe
    auth_success or other session identity. Each client gets its own
    queue so a second EventSource cannot steal events from the kiosk.
    Keepalive comments every 15 seconds.

    Returns:
        StreamingResponse: An SSE text/event-stream response.

    Raises:
        HTTPException: 403 if the client is not loopback; 503 if the
            app context is not ready.
    """
    ctx = ctx_module.context
    if ctx is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    subscribe = getattr(ctx, "subscribe_sse", None)
    unsubscribe = getattr(ctx, "unsubscribe_sse", None)
    queue: asyncio.Queue[dict[str, Any]]
    if callable(subscribe) and isinstance(getattr(ctx, "_sse_subscribers", None), list):
        queue = subscribe()
    else:
        queue = ctx.sse_queue

    async def event_generator() -> AsyncIterator[str]:
        """Yield SSE-formatted events from this client's queue."""
        try:
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    event_name = data.get("event", "message")
                    yield f"event: {event_name}\ndata: {json.dumps(data)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            if callable(unsubscribe) and queue is not getattr(ctx, "sse_queue", None):
                unsubscribe(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


# --- Session Endpoints ------------------------------------------------------

@router.get("/api/session")
def get_session_status(_: None = Depends(require_loopback)) -> dict[str, Any]:
    """Check current session state (kiosk Chromium / loopback only).

    LAN browsers must not hitchhike the process-global kiosk identity.

    Returns:
        dict: ``{"active": bool, "user": dict|None, "overlay": bool}`` with
              user id, name, and role if a session is active. ``overlay`` is
              True while the hidden admin / Register Device UI owns auto-intent.
    """
    if ctx_module.context is None or not ctx_module.context.session_mgr.has_active_session:
        return {"active": False, "user": None, "overlay": False}
    session = ctx_module.context.session_mgr.current_session
    if session is None:
        return {"active": False, "user": None, "overlay": False}
    user = session.user
    return {
        "active": True,
        "overlay": bool(ctx_module.context.admin_overlay_open),
        "user": {
            "id": user.id,
            "name": user.display_name,
            "role": user.role.value,
        },
    }


@router.post("/api/session/end")
def end_session(
    user_session: UserSession = Depends(require_session),
) -> dict[str, bool]:
    """End the current session (End Session button).

    Terminates the active session and pushes a ``session_ended`` SSE event
    so that all connected clients are notified.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True}``.
    """
    _end_kiosk_session()
    return {"success": True}


@router.post("/api/session/touch")
def touch_session(
    user_session: UserSession = Depends(require_session),
) -> dict[str, bool]:
    """Reset the inactivity timer (called on any UI interaction).

    The ``require_session`` dependency already calls ``touch()`` — this
    endpoint exists so the frontend can explicitly ping the session.

    Args:
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True}``.
    """
    # touch() already called by require_session dependency
    return {"success": True}


# --- Device Endpoints -------------------------------------------------------

@router.get("/api/devices")
def list_devices(
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> list[dict[str, Any]]:
    """List tagged locker devices with borrower info for the kiosk UI.

    The borrow and return grids show only units that have a sticker bound,
    plus any unit currently out on loan so an unbind cannot strand it — a
    registered row without a tag otherwise stays on the admin manage list
    (``GET /api/admin/devices``) until a sticker is bound. The current
    user's own borrowed devices show ``"You"`` as the borrower.

    Args:
        db: Database session (injected by ``get_db``).
        user_session: The active session (injected by ``require_session``).

    Returns:
        list[dict]: One dict per listed device with id, name, status,
                    borrower_name, etc.
    """
    devices = DeviceRepository.list_kiosk_feed(db)
    current_user_id = user_session.user.id
    today, warn_days = calibration_snapshot()
    return [
        _device_payload(
            d, current_user_id=current_user_id, today=today, warn_days=warn_days
        )
        for d in devices
    ]


@router.post("/api/devices/{device_id}/borrow")
def borrow_device(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Borrow a device by ID.

    Delegates to ``LockerService.borrow_device`` which enforces the per-user
    borrow limit and device availability constraints.

    Args:
        device_id: Primary key of the device to borrow.
        db: Database session (injected by ``get_db``).
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "message": str, "device_id": int,
        "device_name": str, "pm_number": str | None, "locker_slot": int | None,
        "calibration_state": str | None, "calibration_warning": str | None}``
        on success, or ``{"success": False, "message": str}`` on refusal.
    """
    outcome = LockerService.borrow_device(db, user_session, device_id)
    device = outcome.device or DeviceRepository.find_by_id(db, device_id)
    device_name = device.name if device else f"Device {device_id}"

    if outcome:
        return {
            "success": True,
            "message": f"{device_name} borrowed.",
            "device_id": device.id if device else device_id,
            "device_name": device_name,
            "pm_number": device.pm_number if device else None,
            "locker_slot": device.locker_slot if device else None,
            "calibration_state": outcome.calibration_state,
            "calibration_warning": outcome.calibration_warning,
        }
    refusal = f"Could not borrow {device_name}"
    if outcome.reason:
        refusal += f": {outcome.reason}"
    return {"success": False, "message": f"{refusal}."}


@router.post("/api/devices/{device_id}/return")
def return_device(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Return a device by ID.

    Delegates to ``LockerService.return_device`` which checks borrower
    ownership (admins may return on behalf of other users).

    Args:
        device_id: Primary key of the device to return.
        db: Database session (injected by ``get_db``).
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "message": str, "device_id": int,
        "device_name": str, "pm_number": str | None, "locker_slot": int | None}``
        on success, or ``{"success": False, "message": str}`` on refusal.
    """
    device = DeviceRepository.find_by_id(db, device_id)
    device_name = device.name if device else f"Device {device_id}"

    # LockerService.return_device -> (success, kiosk-safe message); the API
    # keeps its own response wording for contract stability.
    success, _message = LockerService.return_device(db, user_session, device_id)

    if success:
        return {
            "success": True,
            "message": f"{device_name} returned.",
            "device_id": device.id if device else device_id,
            "device_name": device_name,
            "pm_number": device.pm_number if device else None,
            "locker_slot": device.locker_slot if device else None,
        }
    return {"success": False, "message": f"Could not return {device_name}."}


@router.post("/api/devices/{device_id}/transfer")
def transfer_device(
    device_id: int,
    db: Session = Depends(get_db),
    user_session: UserSession = Depends(require_session),
) -> dict[str, Any]:
    """Transfer responsibility for a borrowed device to the current user.

    Delegates to ``LockerService.transfer_device`` which records a return for
    the original borrower, a borrow for the new user, and triggers the Excel
    Location write-back. The device stays borrowed; only the current holder
    changes.

    Args:
        device_id: Primary key of the device to transfer.
        db: Database session (injected by ``get_db``).
        user_session: The active session (injected by ``require_session``).

    Returns:
        dict: ``{"success": True, "message": str,
        "calibration_state": str | None, "calibration_warning": str | None}``
        on success, or ``{"success": False, "message": str}`` on refusal.
    """
    outcome = LockerService.transfer_device(db, user_session, device_id)
    device = outcome.device or DeviceRepository.find_by_id(db, device_id)
    device_name = device.name if device else f"Device {device_id}"

    if outcome:
        return {
            "success": True,
            "message": f"{device_name} transferred to you.",
            "calibration_state": outcome.calibration_state,
            "calibration_warning": outcome.calibration_warning,
        }
    refusal = f"Could not transfer {device_name}"
    if outcome.reason:
        refusal += f": {outcome.reason}"
    return {"success": False, "message": f"{refusal}."}


# --- Registration Endpoints -------------------------------------------------

@router.post("/api/register")
def start_registration(
    body: RegisterRequest,
    db: Session = Depends(get_db),
    _: None = Depends(require_loopback),
) -> dict[str, Any]:
    """Begin self-registration: validate name against approved list, await NFC tap.

    The submitted name must exist in the ``registrants`` table (populated from
    the "Location" column during source Excel import), OR belong to an active
    cardless ("pending card") user — allowing that person to claim their row at
    the kiosk. If the name is neither approved nor cardless, the request is
    rejected with 403 — the user must contact an admin for manual
    registration. A name whose user already has a card is rejected with 409.
    Creates a ``PendingRegistration`` that the NFC bridge loop will detect on
    the next card tap.

    Args:
        body: Request body with the user's display name.
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``{"success": True, "message": str}``.

    Raises:
        HTTPException: 503 if system not ready, 409 if session active or the
                       name already has a card, 403 if name is neither in the
                       approved registrants list nor a cardless user.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    if ctx_module.context.session_mgr.has_active_session:
        raise HTTPException(status_code=409, detail="A session is active. End it first.")

    conflict = _pending_nfc_conflict()
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    clean_name = body.name.strip()

    # A user who already has a card must not re-register (any name casing).
    existing_user = UserRepository.find_by_display_name(db, clean_name)
    if existing_user is not None and existing_user.uid_hmac is not None:
        raise HTTPException(
            status_code=409,
            detail="A card is already registered for this name.",
        )

    # Allow self-registration for approved names, and for active cardless users
    # so they can claim their pending-card row by tapping their NFC card.
    # Deactivated cardless users cannot self-register without an admin.
    registrant = RegistrantRepository.find_by_name(db, clean_name)
    if (
        existing_user is not None and not existing_user.is_active
    ) or (
        registrant is None
        and not (
            existing_user is not None
            and existing_user.uid_hmac is None
            and existing_user.is_active
        )
    ):
        admins = UserService.get_active_admin_names(db)
        admin_suffix = f" ({', '.join(admins)})" if admins else ""
        raise HTTPException(
            status_code=403,
            detail=(
                "Name not found in approved list. "
                f"Contact an admin{admin_suffix} for manual registration."
            ),
        )

    # Claim the existing row's canonical spelling so the card binds to it.
    resolved_name = (
        existing_user.display_name if existing_user is not None else clean_name
    )

    assign_pending_tag_bind(ctx_module.context, None)
    assign_pending_registration(
        ctx_module.context,
        PendingRegistration(display_name=resolved_name),
    )
    logger.info("Registration started for '%s'. Awaiting card tap.", resolved_name)
    return {"success": True, "message": "Tap your NFC card to complete registration."}


@router.post("/api/register/cancel")
def cancel_registration(_: None = Depends(require_loopback)) -> dict[str, bool]:
    """Cancel a pending self-registration.

    Clears the pending registration state so the next card tap will not
    trigger enrollment. Does not clear a dashboard-armed device-tag
    bind. Loopback-only so a LAN client cannot cancel a kiosk or dashboard bind.

    Returns:
        dict: ``{"success": True, "cancelled": bool}`` — ``cancelled`` is
              True if a registration (or kiosk bind) was actually pending.

    Raises:
        HTTPException: 503 if system not ready; 403 if not loopback.
    """
    if ctx_module.context is None:
        raise HTTPException(status_code=503, detail="System not ready.")

    ctx = ctx_module.context
    with pending_state_lock:
        bind = ctx.pending_tag_bind
        keep_dashboard = bind is not None and bool(
            getattr(bind, "from_dashboard", False)
        )
        # A dashboard-armed enrollment window belongs to its token — the
        # kiosk cancel path must not clear it (same protection as binds).
        reg = ctx.pending_registration
        keep_reg = reg is not None and bool(
            getattr(reg, "from_dashboard", False)
        )
        was_pending = (reg is not None and not keep_reg) or (
            bind is not None and not keep_dashboard
        )
        if not keep_reg:
            assign_pending_registration(ctx, None)
        if not keep_dashboard:
            assign_pending_tag_bind(ctx, None)
    return {"success": True, "cancelled": was_pending}


@router.get("/api/registrants")
def get_registrants(db: Session = Depends(get_db)) -> dict[str, list[str]]:
    """Return the list of approved names available for self-registration.

    Reads the ``registrants`` table (populated from the "Location"
    column during source Excel import) and filters out names that already have
    an active User record — those people are already registered and do not need
    to appear in the selection list. Also includes ``admin_names`` (display
    names of active admin users) so the kiosk can show who to contact for
    manual registration or unrecognized card help. No session required; this
    is a public endpoint called from the idle/registration screen.

    Args:
        db: Active database session (injected by ``get_db``).

    Returns:
        dict: ``{"names": list[str], "admin_names": list[str]}``.
    """
    return {
        "names": UserService.get_available_registrants(db),
        "admin_names": UserService.get_active_admin_names(db),
    }


@router.post("/api/kiosk/display")
def kiosk_display_heartbeat(
    body: KioskDisplayBody,
    _: None = Depends(require_loopback),
) -> dict[str, bool]:
    """Record the screen the kiosk is showing (loopback / kiosk Chromium).

    The dashboard Display tab polls this snapshot. This endpoint does not
    change kiosk navigation. A missing AppContext is a no-op, not a 500.

    Args:
        body: Screen id from the kiosk (``idle``, ``main-menu``, ``borrow``, …).

    Returns:
        dict: ``ok`` true after the id is stored (or skipped).
    """
    ctx = ctx_module.context
    if ctx is None:
        return {"ok": True}
    ctx.kiosk_screen = _normalize_kiosk_screen(body.screen)
    return {"ok": True}
