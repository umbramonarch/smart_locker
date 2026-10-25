"""
File: location_writeback.py
Description: Pi → Excel write-back of the Location column only, matched by PM.
             Locker available (or any non-borrowed state) writes a stable
             in-locker token; borrowed writes the borrower's display name.
             Other columns and sheets are left untouched. Never inserts rows.
Project: smart_locker/sync
Notes: Called after borrow/return, Register Device, device deletion, and
       source import. A locked or missing workbook is logged and skipped —
       the kiosk and SQLite stay correct; the next sync retries. Dashboard
       owner edit uses write_location_value for one PM. Unchanged cells skip
       the save so a local file-watcher cannot loop. If the sheet changes
       between copy and replace, the write is retried from the latest file
       so catalog edits are not reverted.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from config.settings import in_locker_token
from smart_locker.database.models import Device, DeviceStatus
from smart_locker.database.repositories import DeviceRepository
from smart_locker.services.time_sync import now_utc
from smart_locker.sync.source_import import (
    find_column,
    location_candidates,
    pm_candidates,
    pm_match_key,
)

logger = logging.getLogger(__name__)

# Default in-locker token when SMART_LOCKER_IN_LOCKER_TOKEN is unset.
# Live writes use config.settings.in_locker_token().
IN_LOCKER_TOKEN = "Locker"

_MAX_RETRIES = 3
_RETRY_DELAY_SECONDS = 1.0
_IO_TIMEOUT_SECONDS = 8.0
_excel_writer_lock = threading.Lock()
_scheduled_lock = threading.Lock()
_scheduled_threads: list[threading.Thread] = []


def _start_writeback_worker(worker: threading.Thread) -> None:
    """Track and start a worker atomically so a drain never joins it too early."""
    with _scheduled_lock:
        _scheduled_threads[:] = [t for t in _scheduled_threads if t.is_alive()]
        _scheduled_threads.append(worker)
        worker.start()


def _pending_cleared_persist_path() -> Path:
    """JSON path for pending deleted-device Location updates (local disk)."""
    from smart_locker.sync import sync_status

    return sync_status._persist_path().with_name("pending_cleared_pms.json")


class _PendingClearedPms(dict[str, str]):
    """In-memory and disk-backed map of deleted PM keys to target Location text.

    Supports both set-like operations (``add(key)``, ``discard(key)``,
    ``key in _pending_cleared_pms``, ``clear()``) and dict mapping from
    ``pm_match_key(pm_number)`` to the desired Excel ``Location`` cell text
    (``""`` for available devices, or the borrower's display name when a
    borrowed device is removed from the locker database). Persisted next to
    ``last_sync.json`` so a service restart while the CIFS share is down does
    not lose queued updates.
    """

    def __init__(self) -> None:
        super().__init__()
        self._loaded = False

    def ensure_loaded(self) -> None:
        """Load persisted entries from disk once per process/reset."""
        if self._loaded:
            return
        self._loaded = True
        path = _pending_cleared_persist_path()
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError, TypeError) as e:
            logger.warning(
                "Pending cleared PMs file %s unreadable (%s) — ignoring.",
                path,
                e,
            )
            return
        if isinstance(data, dict):
            for k, v in data.items():
                key = pm_match_key(str(k))
                if key and key not in self:
                    super().__setitem__(key, "" if v is None else str(v))
        elif isinstance(data, list):
            for item in data:
                key = pm_match_key(str(item))
                if key and key not in self:
                    super().__setitem__(key, "")

    def _save(self) -> None:
        """Persist current entries atomically to disk (or unlink if empty)."""
        path = _pending_cleared_persist_path()
        if not self:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(dict(self), indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError as e:
            logger.warning(
                "Pending cleared PMs file %s not written (%s).", path, e
            )
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def add(self, key: str, location: str = "") -> None:
        """Queue ``key`` with target ``location`` (default ``""``) and persist."""
        self.ensure_loaded()
        super().__setitem__(key, location)
        self._save()

    def discard(self, key: str) -> None:
        """Remove ``key`` if present and persist."""
        self.ensure_loaded()
        if key in self:
            super().pop(key, None)
            self._save()

    def clear(self) -> None:
        """Clear all entries in memory and on disk."""
        super().clear()
        self._loaded = True
        self._save()

    def reset_memory(self) -> None:
        """Clear only in-memory state so the next read reloads from disk (tests)."""
        super().clear()
        self._loaded = False


_pending_cleared_pms = _PendingClearedPms()


class _StaleWorkbook(Exception):
    """The source xlsx changed on disk after we copied it; retry from the latest file."""


@dataclass
class WritebackResult:
    """Outcome of one Location write-back. Never used to fail the kiosk."""

    written: int = 0
    unchanged: int = 0
    skipped: int = 0
    saved: bool = False
    error: str | None = None


_last_writeback_lock = threading.Lock()
_last_writeback: dict[str, Any] | None = None


def _remember_writeback(result: WritebackResult) -> None:
    """Store the latest write-back outcome for ``/api/health``.

    Args:
        result: Outcome of this attempt (success, skip, or error).
    """
    global _last_writeback
    snapshot = {
        "at": now_utc().isoformat(timespec="seconds"),
        "error": result.error,
        "saved": result.saved,
        "written": result.written,
    }
    with _last_writeback_lock:
        _last_writeback = snapshot


def last_writeback() -> dict[str, Any] | None:
    """Return the last Location write-back snapshot, or None if none yet.

    Returns:
        Dict with ``at``, ``error``, ``saved``, ``written``, or None.
    """
    with _last_writeback_lock:
        return dict(_last_writeback) if _last_writeback else None


def _location_value(device: Device) -> str | None:
    """Map one locker device to the Excel location cell, or skip.

    Args:
        device: Locker row (status + optional borrower already loaded).

    Returns:
        Borrower display name when borrowed, the in-locker token when
        available, or None for MAINTENANCE (do not write Location).
    """
    if device.status == DeviceStatus.MAINTENANCE:
        return None
    if device.status == DeviceStatus.BORROWED:
        if device.current_borrower is None:
            logger.warning(
                "Location write-back skipped for %s — BORROWED with no borrower.",
                device.pm_number,
            )
            return None
        name = (device.current_borrower.display_name or "").strip()
        if not name:
            logger.warning(
                "Location write-back skipped for %s — BORROWED with empty borrower name.",
                device.pm_number,
            )
            return None
        return name
    return in_locker_token()


_FORMULA_MARKERS = frozenset("=+-@")


def _stored_location_text(value: Any) -> str:
    """Normalize a Location cell, stripping a leading text-indicator apostrophe.

    Args:
        value: Raw openpyxl cell value.

    Returns:
        Stripped text comparable to a wanted Location string.
    """
    text = _cell_text(value)
    if len(text) >= 2 and text[0] == "'" and text[1] in _FORMULA_MARKERS:
        return text[1:]
    return text


def _assign_location_text(cell: Any, new_value: str) -> None:
    """Write Location as Excel text so ``=+@-`` cannot become a formula.

    Args:
        cell: openpyxl cell to assign.
        new_value: Location text (borrower name, in-locker token, or owner).
    """
    text = "" if new_value is None else str(new_value)
    if text[:1] in _FORMULA_MARKERS:
        text = "'" + text
    cell.value = text
    cell.data_type = "s"


def _cell_text(value: Any) -> str:
    """Normalize an Excel cell to a stripped string.

    Args:
        value: Raw openpyxl cell value.

    Returns:
        Stripped text, or empty string when the cell is empty.
        Integer-valued floats lose the ``.0`` tail (Excel PM cells).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).strip()
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value).strip()


def _wanted_by_pm(session: Session) -> dict[str, str]:
    """Build PM → Location text for every locker device.

    Includes any pending cleared PMs from recently deleted devices whose
    Excel ``Location`` cell could not yet be cleared, unless that PM has
    since been re-registered.

    Args:
        session: Active database session (autoflush sees in-request borrows).

    Returns:
        Mapping of stripped PM number to the location string to write.
    """
    with _scheduled_lock:
        _pending_cleared_pms.ensure_loaded()
        wanted: dict[str, str] = dict(_pending_cleared_pms)
    for device in DeviceRepository.list_all(session):
        pm = (device.pm_number or "").strip()
        if not pm:
            continue
        key = pm_match_key(pm)
        if not key:
            continue
        with _scheduled_lock:
            _pending_cleared_pms.discard(key)
        loc = _location_value(device)
        if loc is None:
            wanted.pop(key, None)
            continue
        wanted[key] = loc
    return wanted


def _replace_into(tmp_path: Path, dest: Path) -> None:
    """Atomically replace ``dest`` with ``tmp_path``, retrying a lock.

    Args:
        tmp_path: Staged workbook in the same directory as ``dest``.
        dest: Target ``device-list.xlsx`` on the share or disk.

    Raises:
        PermissionError: Still locked after ``_MAX_RETRIES`` attempts.
        OSError: Replace failed for a reason other than a lock.
    """
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            tmp_path.replace(dest)
            return
        except PermissionError:
            if attempt < _MAX_RETRIES:
                logger.debug(
                    "Location write-back: %s is locked, retrying in %ss "
                    "(attempt %d/%d)",
                    dest, _RETRY_DELAY_SECONDS, attempt, _MAX_RETRIES,
                )
                time.sleep(_RETRY_DELAY_SECONDS)
            else:
                raise


def _write_once(path: Path, wanted: dict[str, str]) -> WritebackResult:
    """Copy, edit Location, and replace if anything changed.

    Args:
        path: Source ``device-list.xlsx``.
        wanted: PM number → Location text to write.

    Returns:
        Counts of written / unchanged / skipped PMs and whether a save ran.

    Raises:
        OSError: Copy, load, save, or replace failed (caller retries/logs).
    """
    result = WritebackResult()
    if not wanted:
        return result

    mtime = path.stat().st_mtime
    work_fd, work_str = tempfile.mkstemp(suffix=".xlsx")
    os.close(work_fd)
    work_path = Path(work_str)
    dest_path: Path | None = None
    wb = None
    try:
        shutil.copy2(path, work_path)
        wb = load_workbook(work_path)
        ws = wb.active
        headers = [
            str(cell.value).strip() if cell.value else ""
            for cell in ws[1]
        ]
        pm_idx = find_column(headers, pm_candidates())
        loc_idx = find_column(headers, location_candidates())
        if pm_idx is None:
            logger.warning(
                "Location write-back skipped — no PM column in %s (headers: %s).",
                path, headers,
            )
            result.error = "no_pm_column"
            return result
        if loc_idx is None:
            logger.warning(
                "Location write-back skipped — no Location column "
                "in %s (headers: %s).",
                path, headers,
            )
            result.error = "no_location_column"
            return result

        pm_col = pm_idx + 1
        loc_col = loc_idx + 1
        seen: set[str] = set()
        dirty = False
        for row_i in range(2, ws.max_row + 1):
            pm = _cell_text(ws.cell(row=row_i, column=pm_col).value)
            key = pm_match_key(pm)
            if not key or key not in wanted:
                continue
            seen.add(key)
            new_value = wanted[key]
            cell = ws.cell(row=row_i, column=loc_col)
            if _stored_location_text(cell.value) == new_value:
                result.unchanged += 1
                continue
            _assign_location_text(cell, new_value)
            result.written += 1
            dirty = True

        result.skipped = len(wanted) - len(seen)
        if not dirty:
            return result

        dest_fd, dest_str = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
        os.close(dest_fd)
        dest_path = Path(dest_str)
        wb.save(dest_path)
        wb.close()
        wb = None
        try:
            if path.stat().st_mtime != mtime:
                raise _StaleWorkbook()
        except FileNotFoundError:
            raise _StaleWorkbook() from None
        _replace_into(dest_path, path)
        dest_path = None
        result.saved = True
        logger.info(
            "Location write-back: %d written, %d unchanged, %d not in Excel (%s).",
            result.written, result.unchanged, result.skipped, path,
        )
        return result
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                pass
        work_path.unlink(missing_ok=True)
        if dest_path is not None:
            dest_path.unlink(missing_ok=True)


def _discard_cleared_pms(
    live: dict[str, str], res: WritebackResult
) -> None:
    """Remove successfully written deleted-device PMs from ``_pending_cleared_pms``."""
    if res.error is not None:
        return
    with _scheduled_lock:
        _pending_cleared_pms.ensure_loaded()
        done = [
            k
            for k, v in list(_pending_cleared_pms.items())
            if k in live and live[k] == v
        ]
        for k in done:
            _pending_cleared_pms.discard(k)


def write_location_values(
    source_path: str | Path,
    wanted: dict[str, str],
    *,
    engine: Engine | None = None,
    discard_pending_on_success: bool = False,
) -> WritebackResult:
    """Write PM → Location cells. Never raises.

    Serializes application writers. On a stale-file retry, recomputes
    ``wanted`` from committed SQLite when ``engine`` is set. Equal CIFS
    mtime is not treated as proof the sheet is unchanged: the writer lock
    is the concurrency control; the mtime check only detects an external
    edit after our copy.

    Args:
        source_path: Path to ``device-list.xlsx``.
        wanted: Mapping of PM number to Location text (any spelling).
        engine: Optional SQLAlchemy engine; when set, ``wanted`` is rebuilt
            from SQLite on each attempt.
        discard_pending_on_success: When True, drop these PM keys from the
            queued deleted-device clears while still holding
            ``_excel_writer_lock`` once the write has set (or verified)
            every cell. Only the single-PM ``write_location_value`` path
            uses this: it closes the window in which a scheduled write-back
            waiting on the lock could snapshot a stale queued clear and
            overwrite the direct write on its next pass.

    Returns:
        WritebackResult. ``error`` is set when the workbook could not be
        written (missing, locked, no columns). ``saved`` is False when
        nothing changed or the file could not be written.
    """
    result = WritebackResult()
    try:
        path = Path(source_path) if source_path else None
        if path is None or not str(source_path).strip():
            result.error = "unconfigured"
            return result
        if not path.exists():
            logger.warning("Location write-back skipped — file not found: %s", path)
            result.error = "missing"
            return result

        keyed = {pm_match_key(k): v for k, v in (wanted or {}).items() if pm_match_key(k)}

        def _attempt(snapshot: dict[str, str]) -> WritebackResult:
            # Hold the lock for the whole workbook I/O, including after the
            # waiter's timeout: the daemon thread cannot be killed, and a
            # second writer must not _replace_into the same file on hung CIFS.
            with _excel_writer_lock:
                live = snapshot
                if engine is not None:
                    with Session(engine) as session:
                        live = _wanted_by_pm(session)
                res = _write_once(path, live)
                _discard_cleared_pms(live, res)
                if (
                    discard_pending_on_success
                    and res.error is None
                    and not (res.skipped and res.written == 0 and res.unchanged == 0)
                ):
                    # The direct write just set (or verified) these cells, so
                    # any queued deleted-device clear for them is stale.
                    # Discard while the lock is still held: a scheduled
                    # write-back waiting on _excel_writer_lock snapshots
                    # _pending_cleared_pms only after this block, so it can
                    # no longer replay the stale clear over the new owner.
                    with _scheduled_lock:
                        for key in live:
                            _pending_cleared_pms.discard(key)
                return res

        try:
            for attempt in range(1, _MAX_RETRIES + 1):
                try:
                    result = _call_with_timeout(
                        _attempt, _IO_TIMEOUT_SECONDS, keyed
                    )
                    return result
                except TimeoutError:
                    logger.warning(
                        "Location write-back timed out after %ss (%s).",
                        _IO_TIMEOUT_SECONDS, path,
                    )
                    result.error = "timeout"
                    return result
                except _StaleWorkbook:
                    if attempt < _MAX_RETRIES:
                        logger.info(
                            "Location write-back: %s changed during edit, "
                            "retrying (%d/%d).",
                            path, attempt, _MAX_RETRIES,
                        )
                        continue
                    logger.warning(
                        "Location write-back skipped — %s kept changing during edit.",
                        path,
                    )
                    result.error = "stale"
                    return result
        except PermissionError:
            logger.warning(
                "Location write-back skipped — %s is locked (open in Excel).",
                path,
            )
            result.error = "locked"
            return result
        except OSError as e:
            logger.warning(
                "Location write-back skipped — %s unavailable or unwritable (%s).",
                path, e,
            )
            result.error = "unavailable"
            return result
        except Exception:
            logger.exception(
                "Location write-back failed for %s — locker database is unchanged.",
                path,
            )
            result.error = "failed"
            return result
        return result
    finally:
        if result is not None:
            _remember_writeback(result)


def _call_with_timeout(fn: Callable[..., Any], timeout: float, *args: Any) -> Any:
    """Run ``fn`` in a worker thread and abort waiting after ``timeout``.

    The worker cannot be killed; the caller returns so the kiosk is not
    frozen on hung CIFS I/O.

    Args:
        fn: Callable to run.
        timeout: Seconds to wait.
        *args: Positional arguments for ``fn``.

    Returns:
        ``fn``'s return value.

    Raises:
        TimeoutError: Worker still running after ``timeout``.
        Exception: Whatever ``fn`` raised.
    """
    box: list[Any] = []
    err: list[Exception] = []

    def _run() -> None:
        try:
            box.append(fn(*args))
        except Exception as exc:
            err.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    _start_writeback_worker(worker)
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError("excel I/O timeout")
    if err:
        raise err[0]
    return box[0] if box else None


def write_location_value(
    source_path: str | Path, pm_number: str, value: str
) -> WritebackResult:
    """Write one PM's Location cell. Never raises.

    On success (workbook readable and the PM row found), any queued
    deleted-device clear for this PM is discarded while still inside
    ``_excel_writer_lock``, so a scheduled write-back that was waiting on
    the lock cannot snapshot the stale clear and overwrite the value just
    written on its next pass. ``discard_pending_cleared_pm`` stays
    available for callers that need the cleanup without a write.

    Args:
        source_path: Path to ``device-list.xlsx``.
        pm_number: Equipment number to match.
        value: Text to put in the Location cell.

    Returns:
        WritebackResult for that single PM.
    """
    pm = (pm_number or "").strip()
    if not pm:
        return WritebackResult(error="no_pm")
    return write_location_values(
        source_path,
        {pm: (value or "").strip()},
        discard_pending_on_success=True,
    )


def clear_deleted_device_location(
    source_path: str | Path | None,
    pm_number: str,
    location: str = "",
) -> WritebackResult:
    """Update a deleted device's Location cell in Excel, queueing retry on failure.

    Best-effort helper called after a device is permanently deleted from
    SQLite. Writes ``""`` when the device was available in the locker, or the
    borrower's display name when the device was deleted while borrowed (so the
    now-non-locker catalog item retains its holder). If the workbook is
    currently locked or unreachable, the PM key and target location remain in
    ``_pending_cleared_pms`` (persisted next to ``last_sync.json``) and a
    background write-back is scheduled so the next successful write-back
    updates the cell.

    Args:
        source_path: Path to ``device-list.xlsx`` (or None/empty if unconfigured).
        pm_number: Equipment number of the deleted device.
        location: Target Location text (``""`` or borrower display name).

    Returns:
        WritebackResult from the immediate write attempt.
    """
    pm = (pm_number or "").strip()
    key = pm_match_key(pm)
    if not key:
        return WritebackResult(error="no_pm")
    if not source_path or not str(source_path).strip():
        return WritebackResult(error="unconfigured")
    target = (location or "").strip()
    with _scheduled_lock:
        _pending_cleared_pms.add(key, target)
    res = write_location_value(source_path, pm, target)
    if res.error is None:
        with _scheduled_lock:
            _pending_cleared_pms.discard(key)
    else:
        schedule_write_location()
    return res


def discard_pending_cleared_pm(pm_number: str) -> None:
    """Drop a queued deleted-device Location clear for ``pm_number``. Never raises.

    Companion to ``clear_deleted_device_location``: once a direct Location
    write has set a PM's owner (dashboard owner edit on a non-locker PM),
    any queued clear from an earlier device deletion is stale and must not
    overwrite the new owner on the next scheduled write-back.

    Args:
        pm_number: Equipment number whose queued clear should be dropped.
    """
    key = pm_match_key((pm_number or "").strip())
    if not key:
        return
    with _scheduled_lock:
        _pending_cleared_pms.discard(key)


def write_location(session: Session, source_path: str | Path) -> WritebackResult:
    """Write locker location into the Location column. Never raises.

    Args:
        session: Active database session (reads devices; does not commit).
        source_path: Path to the source ``device-list.xlsx``.

    Returns:
        WritebackResult. ``saved`` is False when nothing changed or the
        file could not be written.
    """
    return write_location_values(source_path, _wanted_by_pm(session))


def write_location_with_engine(engine: Engine, source_path: str | Path) -> WritebackResult:
    """Write Location using a short-lived session on ``engine``. Never raises.

    Args:
        engine: SQLAlchemy engine (committed locker state).
        source_path: Path to ``device-list.xlsx``.

    Returns:
        WritebackResult from ``write_location``.
    """
    try:
        with Session(engine) as session:
            return write_location_values(source_path, _wanted_by_pm(session), engine=engine)
    except Exception:
        logger.exception(
            "Location write-back failed for %s — locker database is unchanged.",
            source_path,
        )
        failed = WritebackResult(error="failed")
        _remember_writeback(failed)
        return failed


def maybe_write_location(session: Session) -> None:
    """Write-back when ``SOURCE_EXCEL_PATH`` is set. Never raises.

    Args:
        session: The request/tap session that just changed borrow state.

    Returns:
        None.
    """
    try:
        import config.settings as settings

        path = settings.SOURCE_EXCEL_PATH
        if not path:
            return
        write_location(session, path)
    except Exception:
        logger.exception(
            "Location write-back failed — locker database is unchanged."
        )


def schedule_write_location() -> None:
    """Enqueue Location write-back on a worker thread. Never raises.

    Commits must already be visible on the engine. Empty SOURCE_EXCEL_PATH
    is a no-op. Tests that need the file written call
    ``flush_scheduled_writeback``.
    """
    try:
        import config.settings as settings

        path = settings.SOURCE_EXCEL_PATH
        if not path:
            return
        from smart_locker.database.engine import get_engine

        engine = get_engine()

        def _run() -> None:
            write_location_with_engine(engine, path)

        worker = threading.Thread(
            target=_run, daemon=True, name="location-writeback"
        )
        _start_writeback_worker(worker)
    except Exception:
        logger.exception(
            "Could not schedule Location write-back — locker database is unchanged."
        )


def flush_scheduled_writeback(timeout: float = 15.0) -> None:
    """Drain scheduled and nested I/O workers before test database teardown.

    Args:
        timeout: Total seconds to wait for all workers.

    Raises:
        TimeoutError: Workers remain alive; they stay tracked for the next drain.
    """
    deadline = time.monotonic() + timeout
    while True:
        with _scheduled_lock:
            _scheduled_threads[:] = [t for t in _scheduled_threads if t.is_alive()]
            threads = list(_scheduled_threads)
        if not threads:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Location write-back workers did not finish before teardown")
        for worker in threads:
            worker.join(max(0.0, deadline - time.monotonic()))
