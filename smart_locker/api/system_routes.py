# =============================================================================
# File: smart_locker/api/system_routes.py
# Description: System routes: dashboard page, public site config, health
#              probe, and the no-hardware dev/simulation endpoints.
# Project: smart_locker
# Notes: API layer. /api/config reads every value on each call from the
#        config.settings getters (os.environ). The dev endpoints are inert
#        (404) unless the fake reader is running.
# =============================================================================

import os
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import smart_locker.api.app_context as ctx_module
from smart_locker.api.deps import (
    _FRONTEND_DIR,
    _START_MONOTONIC,
    _is_loopback_request,
    _last_update_status,
    _push_sse,
)
from smart_locker.api.schemas import TapRequest, TimeSyncRequest
from config.settings import (
    asset_label,
    calibration_warn_days,
    default_visible_slots,
    max_borrows,
    max_locker_slot,
    pending_bind_ttl_seconds,
    session_timeout_seconds,
)
from smart_locker.database.engine import check_database_health
from smart_locker.nfc.factory import fake_reader_enabled
from smart_locker.services.time_sync import sync_time_from_client
from smart_locker.sync import sync_status

router = APIRouter()


@router.get("/dashboard")
def serve_dashboard() -> FileResponse:
    """Serve the public dashboard at the documented ``/dashboard`` URL.

    The frontend is mounted via ``StaticFiles(html=True)``, which maps a
    directory to its ``index.html`` but does NOT map a bare name to
    ``<name>.html`` — so ``/dashboard`` would otherwise 404 while only
    ``/dashboard.html`` worked. This route makes the user-facing URL printed in
    the README/GUIDE resolve correctly. Registered before the static mount, so
    it takes priority.

    Returns:
        FileResponse: the dashboard HTML page.
    """
    return FileResponse(_FRONTEND_DIR / "dashboard.html")


@router.get("/api/config")
def public_config() -> dict[str, Any]:
    """Site overlay for the kiosk and dashboard (no auth).

    Returns the display noun for the locker join key. Storage and JSON still
    use ``pm_number``. Excel header extras are not needed in the browser.

    Returns:
        dict: ``asset_label``, the borrow limit, the calibration due-soon
        window in days, the default number of visible locker slots, the
        maximum locker slot, the pending device-tag bind TTL in seconds, and
        the kiosk session idle timeout in seconds, each read from its
        ``config.settings`` getter.
    """
    return {
        "asset_label": asset_label(),
        "max_borrows": max_borrows(),
        "calibration_warn_days": calibration_warn_days(),
        "default_visible_slots": default_visible_slots(),
        "max_locker_slot": max_locker_slot(),
        "pending_bind_ttl_seconds": pending_bind_ttl_seconds(),
        "session_timeout_seconds": session_timeout_seconds(),
    }


@router.get("/api/health")
def health() -> dict[str, Any]:
    """Liveness/health probe (no auth) for remote, hands-off monitoring.

    Returns a small JSON snapshot a remote operator can open in any browser —
    no SSH, no Linux — to confirm the appliance is alive and see at a glance
    whether the database answers, the NFC reader is running, when the last
    source sync ran, and whether Location write-back last succeeded. Every
    probe is individually guarded so this endpoint can NEVER raise and take
    the server down; it always returns HTTP 200, and the ``status`` field is
    ``"ok"`` or ``"degraded"``.

    Returns:
        dict: status, uptime, database/reader liveness, last-sync, and
        last-writeback snapshots.
    """
    ctx = ctx_module.context

    db_ok = check_database_health()

    reader_running = False
    try:
        reader_running = bool(ctx is not None and ctx.reader.is_running)
    except Exception:
        pass

    session_active = False
    try:
        session_active = bool(ctx is not None and ctx.session_mgr.has_active_session)
    except Exception:
        pass

    try:
        last_sync = sync_status.get()
    except Exception:
        last_sync = None

    try:
        from smart_locker.sync.location_writeback import last_writeback as _last_wb

        last_writeback = _last_wb()
    except Exception:
        last_writeback = None

    return {
        "status": "ok" if db_ok else "degraded",
        # Monotonic: a `sudo date` wall-clock jump from the browser clock
        # sync can never skew this negative or by days.
        "uptime_seconds": max(0.0, round(time.monotonic() - _START_MONOTONIC, 1)),
        "database": db_ok,
        "nfc_reader": reader_running,
        "fake_reader": fake_reader_enabled(),
        "session_active": session_active,
        "last_sync": last_sync,
        "last_writeback": last_writeback,
        "update": _last_update_status(),
    }


@router.post("/api/system/time-sync")
def time_sync(body: TimeSyncRequest) -> dict[str, Any]:
    """Synchronize the appliance clock from the caller's browser time (no auth).

    Any PC or phone opening the dashboard POSTs its epoch milliseconds here;
    the backend pushes the time into the OS clock (passwordless sudo date on
    the Pi) or an in-memory fallback offset, so calibration badges,
    transaction timestamps, and the kiosk clock stay correct on the offline,
    RTC-less Pi. The schema-level sanity bounds (2025-01-01Z .. 2100-01-01Z)
    and the service-level validation reject malformed clocks with 422 so a
    bad request can never corrupt the clock. When a sync is applied, a
    ``device_updated`` SSE nudge is broadcast so open kiosk screens refresh
    their calibration badges immediately.

    Args:
        body: TimeSyncRequest with the client ``epoch_ms`` (and an optional
            ISO timestamp kept for diagnostics only).

    Returns:
        dict: ``{"ok": True, "synced": bool, "drift_seconds": float,
        "method": "none"|"system_clock"|"memory_offset", "server_time": str}``.

    Raises:
        HTTPException: 422 when ``epoch_ms`` fails the sanity window.
    """
    try:
        result = sync_time_from_client(body.epoch_ms)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result.get("synced"):
        _push_sse({"event": "device_updated", "time_synced": True})
    return result


# --- Dev / Simulation Endpoints (no-hardware harness) -----------------------
# These drive the simulated NFC reader (FakeNFCReader) so the full
# tap -> authenticate -> SSE flow can be exercised with no hardware. They are
# INERT unless SMART_LOCKER_FAKE_READER is enabled AND the running reader is the
# fake one: otherwise they return 404, so the surface is identical to the
# endpoints not existing. The fake reader must never be enabled in production.

def _running_fake_reader() -> Any:
    """Return the active fake reader, or raise 404 if not in simulation mode.

    A reader counts as simulated only when the env flag is set AND the reader
    actually constructed at startup exposes ``simulate_tap`` — so flipping the
    flag after launch cannot retro-activate these endpoints.

    Returns:
        The running FakeNFCReader instance.

    Raises:
        HTTPException: 404 when the simulation harness is not active.
    """
    reader = ctx_module.context.reader if ctx_module.context is not None else None
    if not fake_reader_enabled() or reader is None or not hasattr(reader, "simulate_tap"):
        raise HTTPException(status_code=404, detail="Not found.")
    return reader


@router.get("/api/dev/status")
def dev_status() -> dict[str, bool]:
    """Report whether the no-hardware simulation harness is active.

    Always present, but only reports True when the fake reader is the running
    reader. The kiosk UI calls this to decide whether to show the simulated-tap
    control; production always reports inactive.

    Returns:
        dict: ``fake_reader`` (bool) and ``default_uid_set`` (bool).
    """
    reader = ctx_module.context.reader if ctx_module.context is not None else None
    active = fake_reader_enabled() and reader is not None and hasattr(reader, "simulate_tap")
    return {
        "fake_reader": bool(active),
        "default_uid_set": bool(os.getenv("SMART_LOCKER_FAKE_DEFAULT_UID")),
    }


@router.post("/api/dev/tap")
def dev_tap(request: Request, body: TapRequest) -> dict[str, bool]:
    """Inject a simulated card tap (simulation mode only).

    Enqueues a ``CardEvent(INSERTED)`` so the normal NFC bridge runs exactly as
    for a real tap — work-card login/logout, device-tag auto-intent, or a
    pending registration / tag-bind intercept. The UID is never logged.
    When the fake reader is on, the caller must be loopback so a LAN host
    cannot inject taps.

    Args:
        request: Incoming ASGI request (loopback check; not X-Forwarded-For).
        body: TapRequest with an optional ``uid`` (falls back to the
            ``SMART_LOCKER_FAKE_DEFAULT_UID`` env var).

    Returns:
        dict: ``{"ok": True}`` once the event is queued.

    Raises:
        HTTPException: 404 if simulation mode is off; 403 if not loopback;
            400 if no UID is available.
    """
    reader = _running_fake_reader()
    if not _is_loopback_request(request):
        raise HTTPException(
            status_code=403,
            detail="Kiosk-local access required.",
        )
    uid = (body.uid or os.getenv("SMART_LOCKER_FAKE_DEFAULT_UID") or "").strip()
    if not uid:
        raise HTTPException(
            status_code=400,
            detail="No UID supplied and SMART_LOCKER_FAKE_DEFAULT_UID is not set.",
        )
    reader.simulate_tap(uid)
    return {"ok": True}
