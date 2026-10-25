"""
File: test_writeback_lifecycle.py
Description: Regression coverage for write-back workers and database teardown.
Project: smart_locker/tests
Notes: Events make worker completion deterministic without racing SQLite itself.
"""

import threading

import pytest

import smart_locker.database.engine as eng_mod
from smart_locker.sync import location_writeback as wb
from tests import conftest as unit_fixtures
from tests.api import conftest as api_fixtures
from tests.e2e import conftest as e2e_fixtures


@pytest.mark.parametrize("fixture_kind", ["unit", "api", "e2e"])
def test_database_fixture_drains_writeback_before_dispose(monkeypatch, fixture_kind):
    """Every database fixture joins its workers before disposing their engine."""
    if fixture_kind == "unit":
        fixture = unit_fixtures.db_session.__wrapped__()
    elif fixture_kind == "api":
        fixture = api_fixtures._db_setup.__wrapped__()
    else:
        fixture = e2e_fixtures.e2e.__wrapped__(monkeypatch)
    next(fixture)
    engine = eng_mod.get_engine()
    release = threading.Event()
    finished = threading.Event()

    def writeback(*_args):
        assert release.wait(5), "fixture never joined its write-back worker"
        finished.set()

    monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", "unused-test-workbook.xlsx")
    monkeypatch.setattr(wb, "write_location_with_engine", writeback)
    wb.schedule_write_location()
    with wb._scheduled_lock:
        worker = wb._scheduled_threads[-1]
    original_join = worker.join
    original_dispose = engine.dispose

    def join(timeout=None):
        release.set()
        original_join(timeout)

    def dispose(*args, **kwargs):
        assert finished.is_set(), "database disposed before write-back completed"
        return original_dispose(*args, **kwargs)

    monkeypatch.setattr(worker, "join", join)
    monkeypatch.setattr(engine, "dispose", dispose)
    try:
        with pytest.raises(StopIteration):
            next(fixture)
        assert finished.is_set()
    finally:
        release.set()
        original_join(5)
        fixture.close()
        eng_mod.reset_engine()


def test_flush_timeout_keeps_unfinished_worker_tracked(monkeypatch):
    """A timed-out drain must fail rather than authorize unsafe DB teardown."""
    release = threading.Event()
    monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", "unused-test-workbook.xlsx")
    monkeypatch.setattr(wb, "write_location_with_engine", lambda *_: release.wait(5))
    wb.schedule_write_location()
    with wb._scheduled_lock:
        worker = wb._scheduled_threads[-1]
    try:
        with pytest.raises(TimeoutError, match="write-back"):
            wb.flush_scheduled_writeback(timeout=0)
        assert worker in wb._scheduled_threads
    finally:
        release.set()
        worker.join(5)
        wb.flush_scheduled_writeback()


def test_flush_tracks_excel_worker_after_io_timeout():
    """Nested I/O can outlive its caller and must also finish before teardown."""
    release = threading.Event()
    finished = threading.Event()

    def delayed_io():
        assert release.wait(5)
        finished.set()

    try:
        with pytest.raises(TimeoutError, match="excel I/O"):
            wb._call_with_timeout(delayed_io, 0)
        with pytest.raises(TimeoutError, match="write-back"):
            wb.flush_scheduled_writeback(timeout=0)
    finally:
        release.set()
        assert finished.wait(5)
        wb.flush_scheduled_writeback()
