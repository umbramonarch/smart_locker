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
       owns every piece of in-memory clock state.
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
    with _time_sync_lock:
        _time_offset_seconds = 0.0
        _lan_forward_floor_epoch = None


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
    """Remember the audit floor that predates a forward LAN clock jump.

    Only the first jump in a chain is recorded, so jumping 2099 -> 2100
    cannot raise the floor over the rows the first jump already mis-stamped.

    Args:
        pre_jump_floor_epoch: Newest transaction time (epoch seconds) read
            before the jump; 0.0 when the audit trail was empty.
    """
    global _lan_forward_floor_epoch
    with _time_sync_lock:
        if _lan_forward_floor_epoch is None:
            _lan_forward_floor_epoch = pre_jump_floor_epoch


def clear_lan_forward_floor() -> None:
    """Drop the recorded forward-jump floor after the clock is corrected.

    Called once a backward correction is applied, so the bound reverts to the
    live audit trail (including any rows stamped during the bad window).
    """
    global _lan_forward_floor_epoch
    with _time_sync_lock:
        _lan_forward_floor_epoch = None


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
