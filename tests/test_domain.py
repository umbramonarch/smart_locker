# =============================================================================
# File: tests/test_domain.py
# Description: Tests for domain identifier/date helpers and settings getters.
# Project: smart_locker
# Notes: Also checks the sync.source_import re-exports stay identical.
# =============================================================================

import importlib
from datetime import date, datetime

import pytest

from config import settings
from smart_locker.domain import (
    normalize_pm,
    parse_calibration_due,
    parse_date,
    pm_match_key,
)
from smart_locker.sync import source_import


def test_reexports_are_same_objects() -> None:
    assert source_import.normalize_pm is normalize_pm
    assert source_import.pm_match_key is pm_match_key
    assert source_import.parse_date is parse_date
    assert source_import.parse_calibration_due is parse_calibration_due


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        (1001.0, "1001"),
        (1001, "1001"),
        (12.5, "12.5"),
        ("  1001.0 ", "1001"),
        ("PM-7.0", "PM-7.0"),
        ("-5.0", "-5"),
    ],
)
def test_normalize_pm(raw: object, expected: str) -> None:
    assert normalize_pm(raw) == expected


def test_pm_match_key_casefolds() -> None:
    assert pm_match_key(" Ab-1.0 ") == "ab-1.0"
    assert pm_match_key(1001.0) == "1001"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("garbage", None),
        (date(2026, 1, 2), date(2026, 1, 2)),
        (datetime(2026, 1, 2, 5, 0), date(2026, 1, 2)),
        ("02.01.2026", date(2026, 1, 2)),
        ("2026-01-02", date(2026, 1, 2)),
        ("02/01/2026", date(2026, 1, 2)),
    ],
)
def test_parse_date(raw: object, expected: date | None) -> None:
    assert parse_date(raw) == expected


def test_parse_calibration_due() -> None:
    assert parse_calibration_due(None) is None
    assert parse_calibration_due(datetime(2026, 3, 4, 9)) == date(2026, 3, 4)
    assert parse_calibration_due(" 2026-03-04 ") == date(2026, 3, 4)
    assert parse_calibration_due("04.03.2026") == date(2026, 3, 4)
    assert parse_calibration_due("nope") is None


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SMART_LOCKER_MAX_BORROWS",
        "SMART_LOCKER_MIN_SLOTS",
        "SMART_LOCKER_MAX_LOCKER_SLOT",
        "SMART_LOCKER_SESSION_TIMEOUT",
        "SMART_LOCKER_PENDING_BIND_TTL",
        "SMART_LOCKER_CALIBRATION_WARN_DAYS",
        "SMART_LOCKER_ASSET_LABEL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert settings.max_borrows() == 15
    assert settings.default_visible_slots() == 12
    assert settings.max_locker_slot() == 500
    assert settings.session_timeout_seconds() == 120
    assert settings.pending_bind_ttl_seconds() == 60
    assert settings.calibration_warn_days() == 14
    assert settings.asset_label() == "PM number"


def test_settings_getters_respect_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "7")
    monkeypatch.setenv("SMART_LOCKER_MIN_SLOTS", "8")
    monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "30")
    monkeypatch.setenv("SMART_LOCKER_SESSION_TIMEOUT", "45")
    monkeypatch.setenv("SMART_LOCKER_PENDING_BIND_TTL", "15")
    monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "3")
    monkeypatch.setenv("SMART_LOCKER_ASSET_LABEL", "Asset tag")
    assert settings.max_borrows() == 7
    assert settings.default_visible_slots() == 8
    assert settings.max_locker_slot() == 30
    assert settings.session_timeout_seconds() == 45
    assert settings.pending_bind_ttl_seconds() == 15
    assert settings.calibration_warn_days() == 3
    assert settings.asset_label() == "Asset tag"


def test_settings_constants_exist() -> None:
    for name in (
        "MAX_BORROWS",
        "DEFAULT_VISIBLE_SLOTS",
        "MAX_LOCKER_SLOT",
        "SESSION_TIMEOUT_SECONDS",
        "PENDING_BIND_TTL_SECONDS",
        "CALIBRATION_WARN_DAYS",
        "ASSET_LABEL",
    ):
        assert hasattr(settings, name)


@pytest.mark.parametrize("raw", ["0", "-3"])
@pytest.mark.parametrize(
    ("env_name", "getter", "constant"),
    [
        ("SMART_LOCKER_MAX_BORROWS", "max_borrows", "MAX_BORROWS"),
        (
            "SMART_LOCKER_SESSION_TIMEOUT",
            "session_timeout_seconds",
            "SESSION_TIMEOUT_SECONDS",
        ),
        (
            "SMART_LOCKER_PENDING_BIND_TTL",
            "pending_bind_ttl_seconds",
            "PENDING_BIND_TTL_SECONDS",
        ),
    ],
)
def test_settings_non_positive_override_clamps_to_one(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    getter: str,
    constant: str,
    raw: str,
) -> None:
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.setenv(env_name, raw)
    assert getattr(settings, getter)() == 1
    try:
        importlib.reload(settings)
        assert getattr(settings, constant) == 1
    finally:
        monkeypatch.delenv(env_name, raising=False)
        importlib.reload(settings)


def test_settings_session_and_borrow_defaults_preserved_on_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.delenv("SMART_LOCKER_MAX_BORROWS", raising=False)
    monkeypatch.delenv("SMART_LOCKER_SESSION_TIMEOUT", raising=False)
    monkeypatch.delenv("SMART_LOCKER_PENDING_BIND_TTL", raising=False)
    try:
        importlib.reload(settings)
        assert settings.MAX_BORROWS == 15
        assert settings.SESSION_TIMEOUT_SECONDS == 120
        assert settings.PENDING_BIND_TTL_SECONDS == 60
    finally:
        importlib.reload(settings)
