# =============================================================================
# File: smart_locker/api/system_routes.py
# Description: System routes: dashboard page, public site config, health
#              probe, browser clock sync, and the no-hardware dev/simulation
#              endpoints.
# Project: smart_locker
# Notes: API layer. /api/config reads every value on each call from the
#        config.settings getters (os.environ). The dev endpoints are inert
#        (404) unless the fake reader is running. /api/system/time-sync is
#        public by design (the RTC-less Pi has no other clock source) but a
#        non-loopback caller may not rewind past the audit floor — the newest
#        transaction stamped before the last forward LAN jump, or the live
#        newest transaction. See docs/adr/0008-dashboard-auth-model.md.
# =============================================================================

import logging
import os
import threading
import time
from datetime import timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

import smart_locker.api.app_context as ctx_module
from smart_locker.api.deps import (
    _FRONTEND_DIR,
    _START_MONOTONIC,
    _is_loopback_request,
    _last_update_status,
    _push_sse,
    get_db,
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
from smart_locker.database.repositories import TransactionRepository
from smart_locker.nfc.factory import fake_reader_enabled
from smart_locker.services.time_sync import (
    DRIFT_THRESHOLD_SECONDS,
    clear_lan_forward_floor,
    effective_now_epoch,
    get_lan_forward_floor_epoch,
    maybe_reanchor_lan_forward_floor,
    note_lan_forward_jump,
    should_retire_lan_forward_floor,
    sync_time_from_client,
)
from smart_locker.sync import sync_status

logger = logging.getLogger(__name__)

router = APIRouter()

# Serializes a clock-sync guard decision with the sync it authorizes, so a
# truthful rewind cannot clear the forward-jump snapshot in the milliseconds
# between another request's floor read and its `sudo date`. The service owns
# `_time_sync_lock` for the clock state itself and never takes this lock, so
# the two can never deadlock (this one is always acquired first).
_lan_guard_lock = threading.Lock()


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


def _audit_floor_epoch_seconds(db: Session) -> float:
    """Return the newest transaction that a truthful clock could have stamped.

    Rows stamped later than the current effective clock are excluded: a
    transaction cannot legitimately be newer than "now", so any such row was
    written while a bad push had moved the clock into the future. Ignoring
    them is what keeps the bound non-ratcheting — the live audit trail keeps
    those poisoned rows forever, and after the first correction a repeat bad
    push would otherwise record one of them as its floor and pin the appliance
    clock with no LAN way back.

    The cutoff only drops rows *newer than the clock*, so it cannot cover a
    partial rewind (2099 -> 2098) that leaves the appliance years fast: rows
    stamped at 2098 are older than that clock, so they pass the cutoff. That
    case is handled by keeping the forward-jump snapshot until a genuine
    correction lands (``should_retire_lan_forward_floor``), which is why the
    snapshot outlives a rewind that is still in the future.

    Args:
        db: Active database session for the request.

    Returns:
        Epoch seconds of the newest trustworthy ``TransactionLog.timestamp``
        at or before ``effective_now + DRIFT_THRESHOLD_SECONDS``, or 0.0 when
        no row qualifies (no floor to enforce).

    Raises:
        HTTPException: 503 when the audit trail cannot be read, so a caller
            this process cannot verify never gets an unbounded clock write.
    """
    cutoff = effective_now_epoch() + DRIFT_THRESHOLD_SECONDS
    try:
        newest = TransactionRepository.get_newest_timestamp(db, not_after=cutoff)
    except Exception as exc:
        logger.warning("Clock sync refused: cannot read transaction history: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Cannot verify transaction history; clock sync refused.",
        ) from exc
    if newest is None:
        return 0.0
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    return newest.timestamp()


def _record_forward_jump_floor(db: Session) -> None:
    """Snapshot the pre-jump audit floor that a forward LAN jump must not erase.

    The forward direction is the post-power-off repair path, so an unreadable
    audit trail must not 503 it: the snapshot degrades to "no floor" (0.0) and
    the guard returns to the live audit trail after the next backward
    correction, rather than leaving the appliance clock uncorrectable.

    Args:
        db: Active database session for the request.
    """
    try:
        floor_epoch = _audit_floor_epoch_seconds(db)
    except HTTPException:
        logger.warning(
            "Clock sync: audit trail unreadable; forward jump accepted without "
            "a pre-jump floor."
        )
        floor_epoch = 0.0
    note_lan_forward_jump(floor_epoch)


def _bound_lan_clock_sync(epoch_ms: int, db: Session) -> None:
    """Bound a non-loopback clock sync: allow forward jumps, gate rewinds.

    The route is public because the RTC-less Pi has no other clock source, so
    the trust model is "the LAN keeps the appliance clock honest". Two cases:

    - **Forward jump** (the post-power-off direction, and the shape of a bad
      push): accepted, but the newest *trustworthy* transaction is remembered
      as the audit floor. Trustworthy means "at or before the clock as it
      stands now", so rows mis-stamped by an earlier bad jump are skipped
      instead of becoming the floor. Without that snapshot every truthful
      correction afterwards would be measured against rows the jumped clock
      mis-stamped, so a single phone set to 2099 plus one tap would ratchet
      the appliance clock into the future with no LAN way back — and with
      only the snapshot, a repeat push from a still-open dashboard tab would
      re-poison the floor minutes after the first correction.
    - **Rewind**: refused (403) when it would land below the audit floor —
      either the pre-jump snapshot or, with no jump outstanding, the live
      trustworthy newest ``TransactionLog.timestamp``. Rows stamped before
      the clock was jumped therefore stay protected, while rows stamped
      during the bad window never block the correction itself.

    An accepted rewind does NOT retire the snapshot by itself: 2099 -> 2098 is
    a legal rewind that leaves the appliance years fast, so the snapshot is
    kept (see ``_apply_clock_sync``) until a sync lands back at the pre-jump
    clock.

    The floor is also robust to a concurrent truthful rewind clearing the
    snapshot while a forward push is being applied: every read recomputes the
    trustworthy floor from the clock as it stands, so a missing snapshot
    cannot pin a jumped clock.

    Args:
        epoch_ms: Client-supplied epoch in milliseconds.
        db: Active database session used for the audit-trail floor.

    Raises:
        HTTPException: 403 for a refused rewind; 503 when the floor is
            unreadable.
    """
    proposed_epoch = epoch_ms / 1000.0
    effective_now = effective_now_epoch()
    if proposed_epoch > effective_now + DRIFT_THRESHOLD_SECONDS:
        # Forward jump: freeze the pre-jump audit floor exactly once per chain.
        _record_forward_jump_floor(db)
        return
    if proposed_epoch >= effective_now - DRIFT_THRESHOLD_SECONDS:
        return
    floor_epoch = get_lan_forward_floor_epoch()
    if floor_epoch is None:
        floor_epoch = _audit_floor_epoch_seconds(db)
    if floor_epoch > 0.0 and proposed_epoch < floor_epoch:
        logger.warning(
            "Clock sync refused: LAN client tried to move the clock %.0f s "
            "before the audit floor (newest protected transaction).",
            floor_epoch - proposed_epoch,
        )
        raise HTTPException(
            status_code=403,
            detail=(
                "Clock sync refused: a LAN browser cannot move the appliance "
                "clock earlier than the newest protected transaction."
            ),
        )


def _apply_clock_sync(epoch_ms: int) -> dict[str, Any]:
    """Apply one clock sync, retire the snapshot on a real correction, or re-anchor.

    Removing the snapshot because *some* rewind happened would be a mistake: a
    partial rewind (2099 -> 2098) is also a negative drift, yet the appliance
    is still years fast, so the rows written next are still mis-stamped and
    would poison the live floor the moment the snapshot is gone. The snapshot
    is therefore retired only when ``should_retire_lan_forward_floor`` says the
    clock is no longer ahead of an unjumped clock.

    Every other applied sync may still nudge the *baseline* forward (see
    ``maybe_reanchor_lan_forward_floor``). That baseline is only what a
    correction is judged against: the LAN floor, and with it the rewind bound,
    stays at the pre-power-off snapshot until a rewind lands at or below the
    re-anchored baseline and retires the chain. So the post-power-off window is
    not closed by the first correction — a rewind that re-anchors leaves it
    open, and forward-only or dead-band polls never close it at all. Deliberately
    no poll raises the floor or retires the chain on its own: inside the boot
    window a bad push looks exactly like a catch-up, and adopting the row it
    mis-stamped would refuse every truthful correction afterwards.

    A retirement here does not end that window either. The next truthful poll is
    a *forward* jump, so ``_bound_lan_clock_sync`` snapshots a fresh floor with
    a cutoff of the backdated clock plus the dead band, which drops every row
    written since boot and restores the pre-power-off floor. A second backdate is
    then accepted, and the loop repeats until the service restarts with the
    clock back at real time.

    Args:
        epoch_ms: Client-supplied epoch in milliseconds.

    Returns:
        dict: The ``sync_time_from_client`` result payload.

    Raises:
        HTTPException: 422 when the epoch fails the service sanity window.
    """
    try:
        result = sync_time_from_client(epoch_ms)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not result.get("synced"):
        return result
    drift = float(result.get("drift_seconds") or 0.0)
    post_sync = effective_now_epoch()
    if drift < 0.0 and should_retire_lan_forward_floor(post_sync):
        clear_lan_forward_floor()
    elif maybe_reanchor_lan_forward_floor(post_sync, drift):
        logger.info(
            "Clock sync: catch-up baseline re-anchored after a %.0f s skew.",
            drift,
        )
    return result


@router.post("/api/system/time-sync")
def time_sync(
    request: Request,
    body: TimeSyncRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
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

    The route is public because the appliance has no other clock source, so
    the LAN is also the repair path (ADR 0008). Forward jumps are accepted —
    that is how a stale post-power-off clock catches up — and a non-loopback
    rewind is refused only when it would land before the audit floor: the
    newest transaction stamped before the last forward jump, or the live
    newest transaction when no jump is outstanding. Both reads ignore rows
    stamped later than the current effective clock, because such a row can
    only have been written while a bad push had moved the clock into the
    future. A bad forward push therefore cannot ratchet the clock, not even
    when the same dashboard tab repeats it after a correction: the next
    truthful browser always pulls the clock back past rows the jumped clock
    mis-stamped. The snapshot itself is retired only by a *genuine*
    correction — one that lands back at the clock the appliance would show had
    it never been jumped — so a partial rewind (2099 -> 2098) keeps the guard
    armed and a tap written in that window cannot become the next floor. A
    snapshot taken during a normal post-power-off catch-up is the exception:
    ``fake-hwclock`` restores the shutdown time, so its baseline is behind real
    time by the whole outage. On a chain opened within six hours of boot, an
    applied sync within one hour in either direction (ordinary PC/handset skew)
    re-anchors that baseline without dropping the floor, and a later rewind at
    or below the new baseline retires the chain. Until such a rewind arrives the
    LAN floor is still the pre-power-off snapshot, so a rewind above it (a phone
    dated yesterday) is accepted; forward-only corrections and dead-band polls
    never retire the chain before that backdate, and on a site whose only polls
    are in the dead band the backdate does not retire it either. An accepted
    backdate is not transient: the next truthful poll is a forward jump whose
    snapshot cutoff is the backdated clock, so the floor reverts to the
    pre-power-off row, a second backdate is accepted, and the loop repeats until
    the service restarts with the clock back at real time. Past
    ``LAN_CATCH_UP_BOOT_WINDOW_SECONDS`` of uptime the new chain cannot be
    re-anchored, so no arrival order drains it. A chain opened later in the run
    is never re-anchored in the first place, and an eligible one is refused when
    the clock is more than 30 days past its floor, so a far-future bad push
    still cannot be walked down and retired.

    Args:
        request: Incoming ASGI request (loopback check; not X-Forwarded-For).
        body: TimeSyncRequest with the client ``epoch_ms`` (and an optional
            ISO timestamp kept for diagnostics only).
        db: Request-scoped database session used for the backdating floor.

    Returns:
        dict: ``{"ok": True, "synced": bool, "drift_seconds": float,
        "method": "none"|"system_clock"|"memory_offset", "server_time": str}``.

    Raises:
        HTTPException: 422 when ``epoch_ms`` fails the sanity window; 403 when
            a LAN client would rewind the clock below the audit floor; 503
            when that floor cannot be read.
    """
    # Guard decision and the sync it authorizes run as one critical section:
    # a concurrent truthful rewind must not drop the forward snapshot between
    # another request's floor read and its applied jump. Loopback applies take
    # the same lock because they can also retire the snapshot.
    with _lan_guard_lock:
        if not _is_loopback_request(request):
            _bound_lan_clock_sync(body.epoch_ms, db)
        result = _apply_clock_sync(body.epoch_ms)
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
