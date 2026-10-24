"""
File: time_sync.py
Description: Browser-driven clock synchronization for the offline Raspberry
             Pi. Any PC or phone opening the dashboard POSTs its epoch
             milliseconds to /api/system/time-sync; drifts beyond ±5 s are
             pushed into the OS clock via passwordless
             ``sudo -n /usr/bin/date -u -s @<epoch>`` when available, with an
             in-memory offset fallback for hosts without sudo (dev boxes).
Project: smart_locker/services
Notes: The Pi has no battery-backed RTC and no NTP (isolated LAN), so after
       days powered off fake-hwclock restores a stale timestamp and
       calibration math, transaction timestamps, and the kiosk clock drift.
       now_utc() / today_local() are the process-wide "synced clock" readers:
       calibration, SQLAlchemy row defaults (via smart_locker.domain.dates
       utc_now, registered below), sync_status, and Location write-back all
       consume them. _try_set_system_clock never mutates the host kernel clock
       when subprocess.run is unmocked AND we are on a non-POSIX host or under
       pytest, so CI and Windows dev machines stay safe; sudoers grants the
       service account only /usr/bin/date -u -s @[0-9]* (deploy/install).
       The in-memory fallback offset is never treated as permanent: while it
       is non-zero and the raw OS drift still exceeds the threshold, every
       further sync retries the OS clock and clears the offset on success, so
       applying the sudoers drop-in on a running Pi heals it without a
       service restart. The forward-jump floor below is API bookkeeping for
       the LAN backdating bound (api/system_routes.py), kept here so one lock
       owns every piece of in-memory clock state. Because fake-hwclock restores
       the time saved at shutdown, a post-power-off catch-up leaves the
       floor's baseline behind real time by the whole outage; a small (<= 1 h)
       correction on a chain opened right after boot re-anchors that baseline
       (maybe_reanchor_lan_forward_floor) so a *later rewind* can retire the
       chain. Re-anchoring alone does not protect rows written since boot:
       forward-only and dead-band corrections never retire the chain, so the
       window documented in docs/adr/0008-dashboard-auth-model.md can outlast
       the correction that re-anchors it. Nor does an accepted backdate end it:
       the next truthful poll is a forward jump whose snapshot cutoff is the
       backdated clock, so the floor reverts to the pre-power-off row and the
       backdate / truthful-poll loop repeats until a service restart taken with
       the clock back at real time. The re-anchor is refused for a chain
       opened later (not a catch-up) and for a clock more than
       LAN_CATCH_UP_MAX_OUTAGE_SECONDS past the baseline, so a far-future bad
       push cannot be walked down and retired while the appliance is still
       decades fast.
"""

import logging
import os
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from smart_locker.domain.dates import set_utc_clock

logger = logging.getLogger(__name__)

# Sanity window for client-supplied epochs:
# 2025-01-01T00:00:00Z .. 2100-01-01T00:00:00Z — a malformed request can
# never corrupt the clock with a pre-2025 or far-future timestamp.
MIN_VALID_EPOCH_MS = 1_735_689_600_000
MAX_VALID_EPOCH_MS = 4_102_444_800_000

# Drifts within this window are ignored (no sudo date, no offset change).
DRIFT_THRESHOLD_SECONDS = 5.0

# Largest inter-browser skew that still counts as evidence about real time
# when it arrives while a forward-jump chain is open. An ordinary PC or phone
# with a drifting RTC is minutes off at most (there is no NTP on the locker
# LAN), so a correction of up to an hour says "the appliance clock is close to
# what real clients believe" without ever being large enough to be a bad push.
LAN_REANCHOR_MAX_SKEW_SECONDS = 3600.0

# How far past its baseline an open chain may sit and still be treated as a
# post-power-off catch-up rather than a bad push into the future. `fake-hwclock`
# restores the time saved at shutdown, so a real catch-up jumps forward by the
# whole outage; this window covers an appliance left off for weeks. Beyond it
# the chain is assumed to be a bad push: only a full correction retires it, and
# the residual is documented in docs/adr/0008-dashboard-auth-model.md.
LAN_CATCH_UP_MAX_OUTAGE_SECONDS = 30 * 86400.0

# A chain opened this soon after boot (``time.monotonic()`` is boot-relative on
# the Pi) was created by the first browser correcting the stale `fake-hwclock`
# time, so *that* chain is the one whose baseline is short by the outage and is
# allowed to re-anchor on a small skew. A chain opened later was created from a
# clock that was already claiming to be current — a bad push — and must not be
# walkable, or small rewinds could retire it while the appliance is still fast.
LAN_CATCH_UP_BOOT_WINDOW_SECONDS = 6 * 3600.0

# Hard cap on the sudo date call so a hung sudo cannot wedge the request.
_SUDO_DATE_TIMEOUT_SECONDS = 3

# Pristine subprocess.run — used to detect monkeypatching in tests.
_ORIG_SUBPROCESS_RUN = subprocess.run

_time_sync_lock = threading.Lock()
_time_offset_seconds: float = 0.0

# Newest recorded transaction (epoch seconds) that existed just before the
# last accepted FORWARD jump from a non-loopback caller, or None when no jump
# has been accepted since the last correction. The LAN backdating bound reads
# this instead of the live audit trail so rows stamped with a jumped clock
# cannot ratchet the clock into the future: one bad push (a phone set to
# 2099) plus one tap would otherwise make every truthful correction look like
# backdating. Managed through note/gather/clear below, never directly.
_lan_forward_floor_epoch: float | None = None

# Baseline of the forward-jump chain: the offset-corrected clock as it stood
# just before the first jump, plus the monotonic instant it was read. Together
# they estimate the clock had it never been jumped (`anchor_clock + elapsed`),
# which is what decides whether a later rewind is a real correction (retire the
# snapshot) or merely a smaller wrong future clock (keep it). Cleared with the
# floor.
_lan_forward_anchor_clock: float | None = None
_lan_forward_anchor_monotonic: float | None = None

# Whether the outstanding chain was opened while the process was still near
# boot, i.e. it is the first browser correcting the stale `fake-hwclock` time.
# Only such a chain has a baseline that is short by the power-off duration, so
# only it may re-anchor on a small skew; see maybe_reanchor_lan_forward_floor.
_lan_forward_chain_is_boot_catch_up: bool = False


def now_utc() -> datetime:
    """Return the synced current UTC time as a timezone-aware datetime.

    Applies the in-memory fallback offset (set when the OS clock could not be
    updated) on top of ``datetime.now(timezone.utc)``.

    Returns:
        datetime: Current UTC time, timezone-aware, offset-corrected.
    """
    return datetime.now(timezone.utc) + timedelta(seconds=_time_offset_seconds)


def today_local() -> date:
    """Return the synced current date in the server's local timezone.

    Returns:
        date: Today (local timezone) per the synced clock.
    """
    return now_utc().astimezone().date()


def get_time_offset_seconds() -> float:
    """Return the current in-memory fallback offset in seconds.

    Returns:
        float: The offset ``now_utc()`` adds to the system clock; 0.0 when
        the OS clock itself was updated (or no sync has happened).
    """
    return _time_offset_seconds


def reset_time_offset() -> None:
    """Reset every in-memory clock state: the fallback offset and the LAN floor.

    Used on shutdown/test boundaries. Clearing the forward-jump floor returns
    the LAN backdating bound to the live audit trail.
    """
    global _time_offset_seconds, _lan_forward_floor_epoch
    global _lan_forward_anchor_clock, _lan_forward_anchor_monotonic
    global _lan_forward_chain_is_boot_catch_up
    with _time_sync_lock:
        _time_offset_seconds = 0.0
        _lan_forward_floor_epoch = None
        _lan_forward_anchor_clock = None
        _lan_forward_anchor_monotonic = None
        _lan_forward_chain_is_boot_catch_up = False


def effective_now_epoch() -> float:
    """Return the offset-corrected current time as epoch seconds.

    Reads the fallback offset under ``_time_sync_lock`` so a concurrent
    ``sync_time_from_client`` cannot produce a half-applied offset. The lock
    is only held for the read; a sync in flight (including its 3 s sudo
    timeout) is not waited on twice.

    Returns:
        float: ``time.time()`` plus the in-memory fallback offset.
    """
    with _time_sync_lock:
        return time.time() + _time_offset_seconds


def get_lan_forward_floor_epoch() -> float | None:
    """Return the audit floor recorded before the last forward LAN jump.

    Returns:
        float | None: Newest transaction time (epoch seconds) that existed
        before the last accepted non-loopback forward jump, or None when no
        jump is outstanding (the live audit trail is authoritative).
    """
    with _time_sync_lock:
        return _lan_forward_floor_epoch


def note_lan_forward_jump(pre_jump_floor_epoch: float) -> None:
    """Remember the audit floor and baseline that predate a forward LAN jump.

    Only the first jump in a chain is recorded, so jumping 2099 -> 2100
    cannot raise the floor over the rows the first jump already mis-stamped.
    The current (pre-jump) clock and a monotonic instant are stored alongside
    the floor so a later sync can tell a genuine correction from a smaller
    wrong future clock. Read under ``_time_sync_lock`` here rather than via
    ``effective_now_epoch`` to avoid re-entering the same lock.

    Args:
        pre_jump_floor_epoch: Newest transaction time (epoch seconds) read
            before the jump; 0.0 when the audit trail was empty.
    """
    global _lan_forward_floor_epoch
    global _lan_forward_anchor_clock, _lan_forward_anchor_monotonic
    global _lan_forward_chain_is_boot_catch_up
    with _time_sync_lock:
        if _lan_forward_floor_epoch is not None:
            return
        _lan_forward_floor_epoch = pre_jump_floor_epoch
        _lan_forward_anchor_clock = time.time() + _time_offset_seconds
        _lan_forward_anchor_monotonic = time.monotonic()
        _lan_forward_chain_is_boot_catch_up = (
            _lan_forward_anchor_monotonic <= LAN_CATCH_UP_BOOT_WINDOW_SECONDS
        )


def get_lan_forward_anchor_clock() -> float | None:
    """Return the pre-jump clock baseline of the outstanding jump chain.

    Returns:
        float | None: The offset-corrected clock (epoch seconds) read just
        before the first forward LAN jump of the chain, or None when no chain
        is outstanding.
    """
    with _time_sync_lock:
        return _lan_forward_anchor_clock


def lan_forward_floor_honest_now() -> float | None:
    """Estimate what the clock would read had the jump chain never happened.

    Adds the monotonic time elapsed since the anchor to the pre-jump clock, so
    the estimate keeps moving even while the appliance clock is stuck in a
    jumped state.

    Returns:
        float | None: Estimated truthful clock (epoch seconds), or None when
        no chain is outstanding (no anchor to extrapolate from).
    """
    with _time_sync_lock:
        if _lan_forward_anchor_clock is None or _lan_forward_anchor_monotonic is None:
            return None
        return _lan_forward_anchor_clock + (
            time.monotonic() - _lan_forward_anchor_monotonic
        )


def should_retire_lan_forward_floor(post_sync_epoch: float) -> bool:
    """Whether a correction brought the clock back to the pre-jump baseline.

    A rewind that merely swaps one wrong future clock for a smaller one (2099
    -> 2098) must NOT retire the snapshot: the appliance may still be ahead of
    real time, so rows written next are still mis-stamped and would otherwise
    poison the very floor the snapshot protects. The snapshot is retired only
    once the clock is no longer ahead of where an unjumped clock would be, so
    the live cutoff — which then drops nothing but genuine future rows — is
    authoritative again.

    Args:
        post_sync_epoch: The effective clock (epoch seconds) after the sync.

    Returns:
        bool: True when the recorded floor may be dropped.
    """
    honest_now = lan_forward_floor_honest_now()
    if honest_now is None:
        # No chain (or no anchor): nothing to protect, so allow the cleanup.
        return get_lan_forward_floor_epoch() is not None
    return post_sync_epoch <= honest_now + DRIFT_THRESHOLD_SECONDS


def maybe_reanchor_lan_forward_floor(
    post_sync_epoch: float, drift_seconds: float
) -> bool:
    """Advance a stale catch-up baseline on evidence that the clock is real.

    The baseline is the pre-jump clock, which after a power-off is behind real
    time by the *entire* outage (`fake-hwclock` restores the shutdown time), so
    a truthful catch-up lands far above the baseline and would never retire the
    chain. That matters beyond bookkeeping: while a chain is open the LAN floor
    is the pre-power-off snapshot, so rows written since boot can be backdated
    over.

    A small correction in either direction — a normal PC-skew push or rewind —
    is two clients agreeing that the clock is within
    ``LAN_REANCHOR_MAX_SKEW_SECONDS`` of right, so it becomes the new baseline
    and a later genuine correction can retire the chain. The floor is left
    alone: rows stamped before the jump stay protected.

    This moves *only* the retirement baseline. The floor — and therefore the
    rewind bound — is still the pre-power-off snapshot until a rewind lands at
    or below the new baseline, and that rewind is what retires the chain. Two
    consequences follow, both pinned by tests:

    - A rewind that arrives here re-anchors and leaves the chain open, so a
      later backdate is still measured against the old snapshot.
    - Forward-only corrections (one fast PC, or a Pi crystal slower than the
      PCs) and dead-band polls (``synced: False``, which never reach here)
      never retire the chain at all, so a backdate can arrive before any
      retirement; with only dead-band polls it does not retire the chain
      either, and the window lasts until a later rewind or a restart.

    Deliberately *not* done here: raising the floor to the newest row at or
    before the post-sync clock, or retiring the chain outright. Inside the boot
    window a bad push is indistinguishable from a genuine catch-up, so a
    ``+10 d`` push followed by one tap makes the row it mis-stamped the newest
    row at or before the jumped clock; adopting it refuses every truthful
    correction afterwards (the permanent pin).

    Nor is an accepted backdate "transient". The clock does come back — the next
    truthful poll applies a forward jump — but that jump opens a *new* chain,
    and its snapshot is read with a cutoff of the backdated clock plus the dead
    band (``_record_forward_jump_floor``), so every row written since boot is
    dropped again and the floor reverts to the pre-power-off row. A second
    backdate is therefore accepted too, and the backdate / truthful-poll loop
    repeats until the service restarts while the clock is back at real time
    (with no chain, the floor is read live at the real clock and the backdate is
    refused). Past ``LAN_CATCH_UP_BOOT_WINDOW_SECONDS`` of uptime the new chain
    is not re-anchorable at all, so not even the "fast PC, then truthful PC"
    order drains it. That is a documented trade, not an oversight; the
    alternative measured a worse failure (a ``+10 min`` push inside the plausible
    band would hand the next snapshot that mis-stamped row as its floor, and then
    refuse a legitimate PC five minutes slow).

    The catch-up guard is what keeps this from undoing the anti-ratchet work.
    A chain opened while the appliance had been up for a while was started from
    a clock that already claimed to be current, so its baseline is *not* short
    by an outage — it is a bad push. Re-anchoring that one would let a client
    walk a wrong future clock down an hour at a time (2099 -> 2098:59 ->
    2098:58) and then retire the snapshot while still decades fast, so
    ``LAN_CATCH_UP_BOOT_WINDOW_SECONDS`` limits the re-anchor to a chain opened
    right after boot, and ``LAN_CATCH_UP_MAX_OUTAGE_SECONDS`` caps how far past
    the floor even that chain may sit.

    Args:
        post_sync_epoch: The effective clock (epoch seconds) after the sync.
        drift_seconds: The drift the sync reported (negative for a rewind).

    Returns:
        bool: True when the baseline was moved forward.
    """
    global _lan_forward_anchor_clock, _lan_forward_anchor_monotonic
    with _time_sync_lock:
        if _lan_forward_floor_epoch is None:
            # No chain outstanding: nothing to re-baseline.
            return False
        if not _lan_forward_chain_is_boot_catch_up:
            # Opened from a clock that claimed to be current: not a catch-up.
            return False
        if abs(drift_seconds) > LAN_REANCHOR_MAX_SKEW_SECONDS:
            return False
        if post_sync_epoch > _lan_forward_floor_epoch + LAN_CATCH_UP_MAX_OUTAGE_SECONDS:
            return False
        _lan_forward_anchor_clock = post_sync_epoch
        _lan_forward_anchor_monotonic = time.monotonic()
        return True


def clear_lan_forward_floor() -> None:
    """Drop the recorded forward-jump floor and its anchor.

    Called once a correction is *confirmed* genuine (see
    ``should_retire_lan_forward_floor``), so the bound reverts to the live
    audit trail.
    """
    global _lan_forward_floor_epoch
    global _lan_forward_anchor_clock, _lan_forward_anchor_monotonic
    global _lan_forward_chain_is_boot_catch_up
    with _time_sync_lock:
        _lan_forward_floor_epoch = None
        _lan_forward_anchor_clock = None
        _lan_forward_anchor_monotonic = None
        _lan_forward_chain_is_boot_catch_up = False


def _try_set_system_clock(epoch_seconds: int) -> bool:
    """Set the OS clock via ``sudo -n /usr/bin/date -u -s @<epoch>``.

    Guards dev machines and CI: when ``subprocess.run`` is NOT monkeypatched
    and we are on a non-POSIX host or running under pytest, the kernel clock
    is never touched and False is returned so the caller falls back to the
    in-memory offset instead.

    Args:
        epoch_seconds: Target UTC time as seconds since the Unix epoch.

    Returns:
        bool: True when the OS clock was updated; False when sudo is
        unavailable, fails, or is deliberately skipped.
    """
    if subprocess.run is _ORIG_SUBPROCESS_RUN and (
        os.name != "posix" or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return False
    try:
        result = subprocess.run(
            ["sudo", "-n", "/usr/bin/date", "-u", "-s", f"@{int(epoch_seconds)}"],
            capture_output=True,
            text=True,
            timeout=_SUDO_DATE_TIMEOUT_SECONDS,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sync_time_from_client(client_epoch_ms: int) -> dict[str, Any]:
    """Synchronize the server clock from a browser-supplied epoch.

    Validates the client epoch against the 2025-01-01Z .. 2100-01-01Z sanity
    window, then measures the drift against the effective current time
    (system clock plus any existing fallback offset). Small drifts (≤
    ``DRIFT_THRESHOLD_SECONDS``) are ignored; larger ones are applied to the
    OS clock when possible (resetting the fallback offset, since the kernel
    clock is then correct for both Python and Chromium) or to the in-memory
    fallback offset otherwise.

    While a fallback offset is in force, an in-band effective drift is not
    proof that all is well: the offset only fixes Python's view, so the call
    retries the OS clock when the raw OS drift still exceeds the threshold and
    drops the offset as soon as ``sudo date`` succeeds. A failed retry keeps
    the offset and reports ``synced: False`` so no repeated ``device_updated``
    nudges are broadcast on hosts that can never set the clock.

    Args:
        client_epoch_ms: Client wall-clock time in milliseconds since the
            Unix epoch (e.g. JavaScript ``Date.now()``).

    Returns:
        dict: ``{"ok": True, "synced": bool, "drift_seconds": float,
        "method": "none"|"system_clock"|"memory_offset",
        "server_time": str}`` — ``server_time`` is the post-sync UTC time.

    Raises:
        ValueError: When ``client_epoch_ms`` is not an int (bools rejected)
            or falls outside the sanity window.
    """
    global _time_offset_seconds
    if not isinstance(client_epoch_ms, int) or isinstance(client_epoch_ms, bool):
        raise ValueError("epoch_ms must be an integer (milliseconds since the Unix epoch).")
    if not MIN_VALID_EPOCH_MS <= client_epoch_ms <= MAX_VALID_EPOCH_MS:
        raise ValueError(
            "epoch_ms must be between "
            f"{MIN_VALID_EPOCH_MS} and {MAX_VALID_EPOCH_MS} "
            "(2025-01-01T00:00:00Z .. 2100-01-01T00:00:00Z)."
        )

    with _time_sync_lock:
        client_epoch_sec = client_epoch_ms / 1000.0
        system_now = time.time()
        effective_now = system_now + _time_offset_seconds
        drift = client_epoch_sec - effective_now
        if abs(drift) <= DRIFT_THRESHOLD_SECONDS:
            # The offset-corrected clock agrees with the client, but when the
            # offset is standing in for a `sudo date` that failed earlier
            # (sudoers drop-in not applied yet, transient timeout, …) the OS
            # kernel clock Chromium, log timestamps, and fake-hwclock read is
            # STILL wrong. Retry the OS clock, and report a sync only when the
            # retry really moved it: reporting an unmocked no-op as synced
            # would re-broadcast a device_updated SSE nudge on every 15-minute
            # dashboard poll on hosts where sudo is permanently unavailable.
            os_drift = client_epoch_sec - system_now
            if _time_offset_seconds != 0.0 and abs(os_drift) > DRIFT_THRESHOLD_SECONDS:
                if _try_set_system_clock(int(client_epoch_sec)):
                    _time_offset_seconds = 0.0
                    logger.info(
                        "Clock sync applied via system_clock (deferred OS clock "
                        "retry): OS clock differed by %.1f second(s).",
                        os_drift,
                    )
                    return {
                        "ok": True,
                        "synced": True,
                        "drift_seconds": round(os_drift, 3),
                        "method": "system_clock",
                        "server_time": now_utc().isoformat(timespec="seconds"),
                    }
            return {
                "ok": True,
                "synced": False,
                "drift_seconds": round(drift, 3),
                "method": "none",
                "server_time": now_utc().isoformat(timespec="seconds"),
            }
        if _try_set_system_clock(int(client_epoch_sec)):
            _time_offset_seconds = 0.0
            method = "system_clock"
        else:
            _time_offset_seconds = client_epoch_sec - time.time()
            method = "memory_offset"
        logger.info(
            "Clock sync applied via %s: client clock differed by %.1f second(s).",
            method,
            drift,
        )
        return {
            "ok": True,
            "synced": True,
            "drift_seconds": round(drift, 3),
            "method": method,
            "server_time": now_utc().isoformat(timespec="seconds"),
        }


# Plug the synced clock into the domain layer so database row defaults
# (smart_locker.database.models._utcnow -> domain.dates.utc_now) follow the
# browser-synced time without the database layer importing services.
set_utc_clock(now_utc)
