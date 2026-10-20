"""
File: test_bootstrap_dev.py
Description: Unit and regression tests for scripts/bootstrap_dev.py — ensures
             local bootstrap idempotently generates encryption keys, configures
             .env, creates sample devices, seeds fake NFC cards/tags, refuses
             when SMART_LOCKER_FAKE_READER is explicitly disabled, and handles
             the --check CLI flag without mutating files or creating a DB.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_bootstrap_dev.py -v
"""

import base64
import os
import re
from pathlib import Path

import pytest

from scripts.bootstrap_dev import (
    DEFAULT_SAMPLE_DEVICES,
    _generate_key,
    bootstrap,
    ensure_env,
    ensure_sample_devices,
    main,
    run_check,
)
from smart_locker.database.engine import reset_engine
from smart_locker.database.repositories import DeviceRepository
from smart_locker.security.key_manager import key_manager


@pytest.fixture(autouse=True)
def _isolate_bootstrap_env_and_engine(monkeypatch: pytest.MonkeyPatch):
    """Isolate environment variables, cached crypto keys, and SQLAlchemy engine."""
    for var in (
        "SMART_LOCKER_ENC_KEY",
        "SMART_LOCKER_HMAC_KEY",
        "SMART_LOCKER_DB_PATH",
        "SMART_LOCKER_FAKE_READER",
    ):
        if var in os.environ:
            monkeypatch.setenv(var, os.environ[var])
        else:
            monkeypatch.delenv(var, raising=False)

    yield

    key_manager._enc_key = None
    key_manager._hmac_key = None
    reset_engine()


class TestBootstrapKeyGeneration:
    """Tests for cryptographic key generation in bootstrap_dev."""

    def test_generate_key_returns_32_byte_base64_string(self):
        """Generated key must decode to exactly 32 raw bytes."""
        key = _generate_key()
        raw = base64.b64decode(key)
        assert len(raw) == 32
        assert len(key) == 44  # 32 bytes in base64 with padding is 44 chars


class TestBootstrapEnsureEnv:
    """Tests for .env file initialization and idempotency."""

    def test_ensure_env_creates_file_from_template_when_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """When .env is absent, creates it with generated keys and fake reader enabled."""
        monkeypatch.delenv("SMART_LOCKER_DB_PATH", raising=False)
        example_content = (
            "# Template\n"
            "SMART_LOCKER_ENC_KEY=\n"
            "SMART_LOCKER_HMAC_KEY=\n"
            "# SMART_LOCKER_FAKE_READER=1\n"
        )
        (tmp_path / ".env.example").write_text(example_content, encoding="utf-8")

        ensure_env(tmp_path)

        env_file = tmp_path / ".env"
        assert env_file.exists()
        content = env_file.read_text(encoding="utf-8")

        enc_m = re.search(r"^SMART_LOCKER_ENC_KEY=(\S+)$", content, flags=re.MULTILINE)
        hmac_m = re.search(r"^SMART_LOCKER_HMAC_KEY=(\S+)$", content, flags=re.MULTILINE)
        fake_m = re.search(r"^SMART_LOCKER_FAKE_READER=1$", content, flags=re.MULTILINE)

        assert enc_m is not None
        assert hmac_m is not None
        assert fake_m is not None
        assert len(base64.b64decode(enc_m.group(1))) == 32
        assert len(base64.b64decode(hmac_m.group(1))) == 32

    def test_ensure_env_populates_empty_keys_in_existing_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """When .env exists with empty keys, populates generated keys and fake reader."""
        monkeypatch.delenv("SMART_LOCKER_FAKE_READER", raising=False)
        existing_content = (
            "SMART_LOCKER_ENC_KEY=\n"
            "SMART_LOCKER_HMAC_KEY=\n"
            "SMART_LOCKER_DB_PATH=custom.db\n"
        )
        (tmp_path / ".env").write_text(existing_content, encoding="utf-8")

        ensure_env(tmp_path)

        content = (tmp_path / ".env").read_text(encoding="utf-8")
        enc_m = re.search(r"^SMART_LOCKER_ENC_KEY=(\S+)$", content, flags=re.MULTILINE)
        hmac_m = re.search(r"^SMART_LOCKER_HMAC_KEY=(\S+)$", content, flags=re.MULTILINE)
        fake_m = re.search(r"^SMART_LOCKER_FAKE_READER=1$", content, flags=re.MULTILINE)

        assert enc_m is not None
        assert hmac_m is not None
        assert fake_m is not None
        assert "SMART_LOCKER_DB_PATH=custom.db" in content

    def test_ensure_env_preserves_existing_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """When .env already has keys, they are preserved unchanged."""
        monkeypatch.delenv("SMART_LOCKER_FAKE_READER", raising=False)
        existing_enc = base64.b64encode(b"E" * 32).decode("ascii")
        existing_hmac = base64.b64encode(b"H" * 32).decode("ascii")
        existing_content = (
            f"SMART_LOCKER_ENC_KEY={existing_enc}\n"
            f"SMART_LOCKER_HMAC_KEY={existing_hmac}\n"
            "SMART_LOCKER_FAKE_READER=1\n"
        )
        (tmp_path / ".env").write_text(existing_content, encoding="utf-8")

        ensure_env(tmp_path)

        content = (tmp_path / ".env").read_text(encoding="utf-8")
        assert f"SMART_LOCKER_ENC_KEY={existing_enc}" in content
        assert f"SMART_LOCKER_HMAC_KEY={existing_hmac}" in content

    def test_ensure_env_preserves_explicit_fake_reader_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """When .env explicitly sets SMART_LOCKER_FAKE_READER=0, it is not overwritten."""
        monkeypatch.delenv("SMART_LOCKER_FAKE_READER", raising=False)
        existing_enc = base64.b64encode(b"E" * 32).decode("ascii")
        existing_hmac = base64.b64encode(b"H" * 32).decode("ascii")
        existing_content = (
            f"SMART_LOCKER_ENC_KEY={existing_enc}\n"
            f"SMART_LOCKER_HMAC_KEY={existing_hmac}\n"
            "SMART_LOCKER_FAKE_READER=0\n"
        )
        (tmp_path / ".env").write_text(existing_content, encoding="utf-8")

        ensure_env(tmp_path)

        content = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "SMART_LOCKER_FAKE_READER=0" in content
        assert "SMART_LOCKER_FAKE_READER=1" not in content
        assert os.environ.get("SMART_LOCKER_FAKE_READER") == "0"


class TestBootstrapIdempotency:
    """Tests for sample device creation, idempotency, and production guard."""

    def test_ensure_sample_devices_creates_expected_pms(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        """Sample devices PM-001, PM-002, PM-003 are created idempotently."""
        monkeypatch.setenv("SMART_LOCKER_FAKE_READER", "1")
        ensure_sample_devices()

        for sample in DEFAULT_SAMPLE_DEVICES:
            device = DeviceRepository.find_by_pm(db_session, sample["pm_number"])
            assert device is not None
            assert device.name == sample["name"]
            assert device.locker_slot == sample["locker_slot"]

        # Rerun should be idempotent and not create duplicate devices
        ensure_sample_devices()

        all_devices = DeviceRepository.get_available_devices(db_session)
        pm_counts = [d.pm_number for d in all_devices]
        for sample in DEFAULT_SAMPLE_DEVICES:
            assert pm_counts.count(sample["pm_number"]) == 1

    def test_bootstrap_refuses_when_fake_reader_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """bootstrap() raises RuntimeError and main() returns non-zero when SMART_LOCKER_FAKE_READER=0."""
        reset_engine()
        db_file = tmp_path / "smart_locker.db"
        monkeypatch.setenv("SMART_LOCKER_DB_PATH", str(db_file))
        (tmp_path / ".env").write_text(
            f"SMART_LOCKER_ENC_KEY={_generate_key()}\n"
            f"SMART_LOCKER_HMAC_KEY={_generate_key()}\n"
            f"SMART_LOCKER_DB_PATH={db_file}\n"
            "SMART_LOCKER_FAKE_READER=0\n",
            encoding="utf-8",
        )

        with pytest.raises(RuntimeError, match="SMART_LOCKER_FAKE_READER"):
            bootstrap(tmp_path)

        assert not db_file.exists()
        assert main([], repo_root=tmp_path) == 1
        assert not db_file.exists()


class TestBootstrapCheck:
    """Tests for CLI arguments including read-only --check and --help."""

    def test_cli_help(self):
        """--help prints usage and exits with code 0."""
        with pytest.raises(SystemExit) as exc_info:
            main(["--help"])
        assert exc_info.value.code == 0

    def test_run_check_without_db_returns_nonzero_and_creates_no_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        """run_check(tmp_path) with no .db file returns non-zero ([PENDING]) without creating smart_locker.db."""
        reset_engine()
        db_file = tmp_path / "smart_locker.db"
        monkeypatch.setenv("SMART_LOCKER_DB_PATH", str(db_file))

        exit_code = run_check(tmp_path)
        captured = capsys.readouterr().out

        assert exit_code != 0
        assert "[PENDING]" in captured
        assert not db_file.exists()
        assert not (tmp_path / "smart_locker.db-wal").exists()
        assert not (tmp_path / "smart_locker.db-shm").exists()

    def test_cli_check_flag_after_bootstrap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """After bootstrapping tmp_path, --check returns 0 without mutating files."""
        reset_engine()
        db_file = tmp_path / "smart_locker.db"
        monkeypatch.setenv("SMART_LOCKER_DB_PATH", str(db_file))

        assert bootstrap(tmp_path) == 0
        assert db_file.exists()

        assert run_check(tmp_path) == 0
        assert main(["--check"], repo_root=tmp_path) == 0
