# =============================================================================
# File: smart_locker/api/deps.py
# Description: Shared FastAPI dependencies and kiosk session / SSE helpers used
#              by every API router module.
# Project: smart_locker
# Notes: API layer. Kiosk session mutations require an active session AND a
#        loopback client (require_session); LAN browsers must not ride the
#        process-global kiosk session. Reads AppContext through
#        smart_locker.api.app_context so tests can swap ``context``.
# =============================================================================

import asyncio
import ipaddress
import json
import time
from collections.abc import Generator
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

import smart_locker.api.app_context as ctx_module
from smart_locker.api.app_context import (
    assign_pending_registration,
    assign_pending_tag_bind,
    pending_state_lock,
)
from smart_locker.auth.session_manager import UserSession
from config.settings import BASE_DIR
from smart_locker.database.engine import get_session_factory
from smart_locker.database.models import Device, DeviceStatus
from smart_locker.services.calibration import calibration_fields

# Static frontend directory (index.html, dashboard.html, …) — used to serve the
# dashboard at the documented bare "/dashboard" URL.
_FRONTEND_DIR = BASE_DIR / "smart_locker" / "frontend"

# Process start time, used for the /api/health uptime field.
# Kept for backward compatibility; /api/health now prefers _START_MONOTONIC.
_START_TIME = time.time()

# Monotonic process start, immune to the wall-clock jumps the browser clock
# sync (sudo date) applies — /api/health uses this for uptime_seconds.
_START_MONOTONIC = time.monotonic()

# Labels for GET /api/dashboard/display. Unknown ids are title-cased.
_KIOSK_SCREEN_LABELS = {
    "idle": "Idle",
    "main-menu": "Main menu",
    "borrow": "Locker",
    "return": "Return",
    "admin": "Admin",
    "register": "Register",
    "device-detail": "Device detail",
    "auth-failed": "Sign-in failed",
}


def get_db() -> Generator[Session, None, None]:
    """Yield a database session for the request, with auto-commit/rollback.

    FastAPI dependency that provides a SQLAlchemy session bound to this
    request. Commits on success, rolls back on exception, and closes this
    session on completion. The factory is a plain sessionmaker (NOT a
    scoped_session) — see engine.get_session_factory for why that matters
    under FastAPI's reused thread pool.

    Yields:
        Session: An active SQLAlchemy database session.
    """
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _is_loopback_request(request: Request) -> bool:
    """Whether the HTTP client is on loopback (kiosk Chromium / local tests).

    Does not trust ``X-Forwarded-For``. Binding ``API_HOST`` to ``0.0.0.0`` is
    not enough: LAN browsers must not pass this check.

    Args:
        request: Incoming ASGI request.

    Returns:
        True for 127.0.0.0/8, ::1, IPv4-mapped loopback, and localhost.
    """
    if request.client is None or not request.client.host:
        return False
    host = request.client.host.strip()
    if host.lower() in {"localhost", "ip6-localhost"}:
        return True
    raw = host.strip("[]")
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return False


def require_session(request: Request) -> UserSession:
    """Require an active kiosk session from a loopback client.

    FastAPI dependency that checks for an active session and returns it.
    Automatically calls ``touch()`` to reset the inactivity timer on
    every request that uses this dependency.

    A process-global session started from the Riverdi is not authorization
    for a LAN browser: bind, unbind, borrow, export, and session-end stay
    kiosk-local. Dashboard endpoints are public.

    Args:
        request: Incoming ASGI request (client address, not X-Forwarded-For).

    Returns:
        UserSession: The currently active kiosk session.

    Raises:
        HTTPException: 403 if the client is not loopback; 401 if no session
            is active.
    """
    if not _is_loopback_request(request):
        raise HTTPException(
            status_code=403,
            detail="Kiosk-local access required.",
        )
    if ctx_module.context is None or not ctx_module.context.session_mgr.has_active_session:
        raise HTTPException(status_code=401, detail="No active session.")
    session = ctx_module.context.session_mgr.current_session
    if session is None:
        raise HTTPException(status_code=401, detail="No active session.")
    ctx_module.context.session_mgr.touch()
    return session


def require_loopback(request: Request) -> None:
    """Refuse appliance and kiosk-session-start calls from the LAN.

    FastAPI dependency. Session start, SSE ``/api/events``, shutdown,
    exit-kiosk, and software update are kiosk-local.

    Args:
        request: Incoming ASGI request.

    Raises:
        HTTPException: 403 if the client is not loopback.
    """
    if not _is_loopback_request(request):
        raise HTTPException(
            status_code=403,
            detail="Kiosk-local access required.",
        )


def _push_sse(payload: dict[str, Any]) -> None:
    """Enqueue an SSE payload; safe from the Starlette threadpool.

    ``asyncio.Queue.put_nowait`` is not thread-safe. When the event loop
    is known, schedule the put on that loop. Fan-out copies the payload
    to every EventSource subscriber.

    Args:
        payload: Event dict for the kiosk SSE stream.
    """
    ctx = ctx_module.context
    if ctx is None:
        return
    broadcast = getattr(ctx, "broadcast_sse", None)
    subscribers = getattr(ctx, "_sse_subscribers", None)
    if callable(broadcast) and isinstance(subscribers, list):
        try:
            broadcast(payload)
            return
        except Exception:
            pass
    queue = getattr(ctx, "sse_queue", None)
    if queue is None:
        return
    loop = getattr(ctx, "_loop", None)
    try:
        if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            loop.call_soon_threadsafe(queue.put_nowait, payload)
        else:
            queue.put_nowait(payload)
    except Exception:
        pass


def _end_kiosk_session(*, sse_reason: str = "explicit") -> None:
    """Drop the process-global kiosk session and overlay bind state.

    Args:
        sse_reason: ``reason`` field on the ``session_ended`` SSE event.
    """
    ctx = ctx_module.context
    if ctx is None:
        return
    ctx.session_mgr.end_session()
    ctx.admin_overlay_open = False
    assign_pending_tag_bind(ctx, None)
    _push_sse({"event": "session_ended", "reason": sse_reason})


def _clear_expired_pending() -> None:
    """Drop expired registration/bind windows so a new arm can proceed."""
    ctx = ctx_module.context
    if ctx is None:
        return
    with pending_state_lock:
        pending_reg = ctx.pending_registration
        if pending_reg is not None and pending_reg.is_expired:
            assign_pending_registration(ctx, None)
        pending_bind = ctx.pending_tag_bind
        if pending_bind is not None and pending_bind.is_expired:
            assign_pending_tag_bind(ctx, None)


def _pending_nfc_conflict() -> str | None:
    """Message if a non-expired bind or registration already owns the reader.

    Returns:
        Conflict detail, or None if the reader is free.
    """
    _clear_expired_pending()
    ctx = ctx_module.context
    if ctx is None:
        return None
    if ctx.pending_registration is not None:
        return "A registration is already waiting for a card tap."
    if ctx.pending_tag_bind is not None:
        return "A device-tag bind is already waiting for a sticker tap."
    return None


def _device_payload(
    d: Device,
    current_user_id: int | None = None,
    *,
    include_image_path: bool = True,
    today: date | None = None,
    warn_days: int | None = None,
) -> dict[str, Any]:
    """Serialize one locker device for the kiosk/admin/dashboard device feeds.

    Args:
        d: Device row.
        current_user_id: Session user id; their borrows read ``"You"``.
        include_image_path: Whether to include ``image_path`` (omitted on public
            dashboard device feed).
        today: Optional pre-fetched reference date for batch serialization.
        warn_days: Optional pre-fetched due-soon window for batch serialization.

    Returns:
        JSON-ready device record.
    """
    borrower_name = None
    if d.status == DeviceStatus.BORROWED and d.current_borrower_id is not None:
        if d.current_borrower_id == current_user_id:
            borrower_name = "You"
        elif d.current_borrower is not None:
            borrower_name = d.current_borrower.display_name
    payload: dict[str, Any] = {
        "id": d.id,
        "pm_number": d.pm_number,
        "name": d.name,
        "device_type": d.device_type,
        "serial_number": d.serial_number,
        "manufacturer": d.manufacturer,
        "model": d.model,
        "locker_slot": d.locker_slot,
        "description": d.description,
    }
    if include_image_path:
        payload["image_path"] = d.image_path
    payload.update(
        {
            "calibration_due": (
                d.calibration_due.isoformat() if d.calibration_due else None
            ),
            **calibration_fields(
                d.calibration_due, today=today, warn_days=warn_days
            ),
            "status": d.status.value,
            "borrower_name": borrower_name,
            "has_tag": d.tag_hmac is not None,
        }
    )
    return payload


def _normalize_kiosk_screen(raw: str) -> str:
    """Keep a short lowercase screen id (letters, digits, hyphen, underscore).

    Args:
        raw: Value from the kiosk heartbeat.

    Returns:
        Sanitized id, or ``idle`` if nothing usable remains.
    """
    cleaned = "".join(
        ch for ch in (raw or "").strip().lower() if ch.isalnum() or ch in "-_"
    )
    return cleaned[:64] or "idle"


def _kiosk_display_snapshot() -> dict[str, Any]:
    """Build the public Display-tab payload from AppContext.

    Returns:
        ``screen`` and human ``label``. Person names are omitted.
    """
    ctx = ctx_module.context
    screen = "idle"
    raw = getattr(ctx, "kiosk_screen", "idle")
    if isinstance(raw, str) and raw.strip():
        screen = _normalize_kiosk_screen(raw)
    if bool(getattr(ctx, "admin_overlay_open", False)):
        screen = "admin"
    occupied = False
    session_mgr = getattr(ctx, "session_mgr", None)
    if session_mgr is not None and getattr(session_mgr, "has_active_session", False):
        occupied = True
    label = _KIOSK_SCREEN_LABELS.get(screen, screen.replace("-", " ").title())
    return {"screen": screen, "label": label, "occupied": occupied}


def _last_update_status(base_dir: Path | None = None) -> dict[str, Any] | None:
    """Read ``logs/update-status.json`` if present (best-effort).

    Used by the public health probe so the kiosk overlay can see
    success vs rollback after the in-memory admin session is gone.

    Args:
        base_dir: Project root that holds ``logs/``. When omitted, resolves
            ``smart_locker.api.routes.BASE_DIR`` at call time so tests can
            monkeypatch ``routes.BASE_DIR``.

    Returns:
        Parsed status dict, or ``None`` if the marker is missing/unreadable.
    """
    if base_dir is None:
        from smart_locker.api import routes as routes_module

        base_dir = routes_module.BASE_DIR
    path = base_dir / "logs" / "update-status.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
