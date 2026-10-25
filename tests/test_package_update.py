"""
File: test_package_update.py
Description: Hardware-free tests for the Plan 12 single-zip software update
             pipeline: scripts/package_update.py, scripts/copy_update.py alias,
             smart_locker/services/appliance.py (discover_update_package,
             extract_update_zip, merge_env_defaults), scripts/migrate_db.py
             idempotence, and deploy/install/update.sh shell functions.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_package_update.py -v
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import smart_locker.services.appliance as appliance_module
from scripts import copy_update, migrate_db, package_update
from smart_locker.services.appliance import (
    UPDATE_ZIP_NAME,
    discover_update_package,
    extract_update_zip,
    merge_env_defaults,
)
from tests.test_kiosk_deploy import UPDATE_SCRIPT, _find_bash, _shell_path, _write_stub

REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_synthetic_repo(root: Path, *, crlf_scripts: bool = False) -> Path:
    """Create a realistic synthetic Smart Locker repo tree with runtime/secret clutter.

    Args:
        root: Directory to populate as a synthetic repository.
        crlf_scripts: Write ``deploy/`` scripts with Windows ``\\r\\n`` endings when True.

    Returns:
        ``root`` path.
    """
    (root / "smart_locker" / "frontend" / "images").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "deploy" / "install").mkdir(parents=True)
    (root / "deploy" / "kiosk").mkdir(parents=True)
    (root / "deploy" / "systemd").mkdir(parents=True)
    (root / "deploy" / "wheelhouse").mkdir(parents=True)
    (root / "deploy" / "system-packages").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)
    (root / "backups").mkdir(parents=True)
    (root / "venv" / "bin").mkdir(parents=True)
    (root / ".git").mkdir(parents=True)
    (root / "smart_locker" / "__pycache__").mkdir(parents=True)

    # Required application files
    (root / "smart_locker" / "app.py").write_text("# app entry\n", encoding="utf-8")
    (root / "smart_locker" / "frontend" / "app.js").write_text("// ui\n", encoding="utf-8")
    (root / "config" / "settings.py").write_text("# settings\n", encoding="utf-8")
    (root / "scripts" / "migrate_db.py").write_text("# migrate\n", encoding="utf-8")
    (root / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")
    (root / "GUIDE.md").write_text("# Guide\n", encoding="utf-8")
    (root / "README.md").write_text("# Readme\n", encoding="utf-8")
    (root / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    (root / "PROJECT-NOTES.md").write_text("# Notes\n", encoding="utf-8")
    (root / ".python-version").write_text("3.13\n", encoding="utf-8")

    eol = "\r\n" if crlf_scripts else "\n"
    (root / ".env.example").write_bytes(
        (
            f"SMART_LOCKER_ENC_KEY={eol}"
            f"SMART_LOCKER_HMAC_KEY={eol}"
            f"SMART_LOCKER_SESSION_TIMEOUT=120{eol}"
            f"SMART_LOCKER_MAX_BORROWS=15{eol}"
            f"# SMART_LOCKER_FAKE_READER=1{eol}"
        ).encode("utf-8")
    )
    (root / "deploy" / "install" / "update.sh").write_bytes(
        f"#!/usr/bin/env bash{eol}set -euo pipefail{eol}echo ok{eol}".encode("utf-8")
    )
    (root / "deploy" / "install" / "install.sh").write_bytes(
        f"#!/usr/bin/env bash{eol}set -euo pipefail{eol}".encode("utf-8")
    )
    (root / "deploy" / "kiosk" / "start-kiosk.sh").write_bytes(
        f"#!/usr/bin/env bash{eol}echo kiosk{eol}".encode("utf-8")
    )
    (root / "deploy" / "kiosk" / "smart-locker-kiosk.desktop").write_bytes(
        f"[Desktop Entry]{eol}Type=Application{eol}".encode("utf-8")
    )
    (root / "deploy" / "systemd" / "smart-locker.service").write_bytes(
        f"[Unit]{eol}Description=Smart Locker{eol}".encode("utf-8")
    )
    (root / "deploy" / "install" / "sudoers-smart-locker").write_bytes(
        f"# sudoers{eol}".encode("utf-8")
    )

    # Optional dependency artifacts
    (root / "deploy" / "wheelhouse" / "fastapi-0.115.0-py3-none-any.whl").write_bytes(b"WHL")
    (root / "deploy" / "system-packages" / "python3-pyscard_2.0_arm64.deb").write_bytes(b"DEB")

    # Runtime secrets, DBs, caches, and user device photos that MUST be excluded
    (root / ".env").write_text("SMART_LOCKER_ENC_KEY=SUPER_SECRET\n", encoding="utf-8")
    (root / "smart_locker.db").write_bytes(b"SQLITE_DB")
    (root / "smart_locker.db-wal").write_bytes(b"WAL")
    (root / "smart_locker.db-shm").write_bytes(b"SHM")
    (root / "last_sync.json").write_text("{}", encoding="utf-8")
    (root / "pending_cleared_pms.json").write_text("[]", encoding="utf-8")
    (root / "logs" / "smart_locker.log").write_text("log", encoding="utf-8")
    (root / "backups" / "db-1.sqlite").write_bytes(b"BAK")
    (root / "venv" / "bin" / "python").write_text("bin", encoding="utf-8")
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / "smart_locker" / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"PYC")
    (root / "smart_locker" / "frontend" / "images" / "87V.jpg").write_bytes(b"PHOTO")
    (root / "smart_locker" / "frontend" / "images" / "hero_bg.jpg").write_bytes(b"HERO")

    return root


class TestBuildUpdateZip:
    """Tests for scripts/package_update.py and scripts/copy_update.py."""

    def test_build_update_zip_contents_and_strict_exclusions(self, tmp_path: Path) -> None:
        """smart_locker_update.zip includes code/scripts/config and excludes secrets/DB/photos."""
        repo = _seed_synthetic_repo(tmp_path / "repo", crlf_scripts=True)
        out_zip = package_update.build_update_zip(repo)

        assert out_zip == repo / UPDATE_ZIP_NAME
        assert out_zip.is_file()

        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
            assert "smart_locker/app.py" in names
            assert "smart_locker/frontend/app.js" in names
            assert "config/settings.py" in names
            assert "scripts/migrate_db.py" in names
            assert "deploy/install/update.sh" in names
            assert "deploy/kiosk/start-kiosk.sh" in names
            assert "requirements.txt" in names
            assert ".env.example" in names
            assert "GUIDE.md" in names
            assert "README.md" in names
            assert "CHANGELOG.md" in names
            assert "VERSION" in names

            # Forbidden runtime/secret files must never appear
            assert ".env" not in names
            assert "smart_locker.db" not in names
            assert "smart_locker.db-wal" not in names
            assert "smart_locker.db-shm" not in names
            assert "last_sync.json" not in names
            assert "pending_cleared_pms.json" not in names
            assert UPDATE_ZIP_NAME not in names
            assert not any(n.startswith("logs/") for n in names)
            assert not any(n.startswith("backups/") for n in names)
            assert not any(n.startswith("venv/") for n in names)
            assert not any(n.startswith(".git/") for n in names)
            assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)
            assert not any(n.startswith("smart_locker/frontend/images/") for n in names)

            # Default with_deps=False excludes wheelhouse .whl and system-packages .deb
            assert not any(n.endswith(".whl") for n in names)
            assert not any(n.endswith(".deb") for n in names)

            # Every .sh, .service, .desktop, sudoers, and .env.example has strict LF endings
            for check_member in (
                "deploy/install/update.sh",
                "deploy/install/install.sh",
                "deploy/kiosk/start-kiosk.sh",
                "deploy/kiosk/smart-locker-kiosk.desktop",
                "deploy/systemd/smart-locker.service",
                "deploy/install/sudoers-smart-locker",
                ".env.example",
                "VERSION",
            ):
                raw = zf.read(check_member)
                assert b"\r\n" not in raw, f"{check_member} still contains CRLF"
                assert raw.endswith(b"\n")

    def test_build_update_zip_with_deps_includes_wheels_and_debs(self, tmp_path: Path) -> None:
        """--with-deps includes deploy/wheelhouse/*.whl and deploy/system-packages/*.deb."""
        repo = _seed_synthetic_repo(tmp_path / "repo")
        out_zip = package_update.build_update_zip(repo, with_deps=True)

        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
            assert "deploy/wheelhouse/fastapi-0.115.0-py3-none-any.whl" in names
            assert "deploy/system-packages/python3-pyscard_2.0_arm64.deb" in names

    def test_build_update_zip_rebuild_does_not_nest_itself(self, tmp_path: Path) -> None:
        """Running build_update_zip twice in the same repo never zips smart_locker_update.zip."""
        repo = _seed_synthetic_repo(tmp_path / "repo")
        package_update.build_update_zip(repo)
        second = package_update.build_update_zip(repo)

        with zipfile.ZipFile(second, "r") as zf:
            assert UPDATE_ZIP_NAME not in zf.namelist()
            assert not any(n.endswith(".zip") or n.endswith(".zip.tmp") for n in zf.namelist())

    def test_build_update_zip_refuses_non_repo(self, tmp_path: Path) -> None:
        """Building from a folder without smart_locker/app.py raises FileNotFoundError."""
        with pytest.raises(FileNotFoundError):
            package_update.build_update_zip(tmp_path)

    def test_package_update_cli_and_copy_update_alias(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """package_update.main and copy_update.main build the zip and copy to --dest."""
        repo = _seed_synthetic_repo(tmp_path / "repo")
        usb_dir = tmp_path / "usb_drive"
        usb_dir.mkdir()

        monkeypatch.setattr(package_update, "list_removable_drives", lambda: [])
        rc = package_update.main(["--repo", str(repo), "--dest", str(usb_dir)])
        assert rc == 0
        assert (repo / UPDATE_ZIP_NAME).is_file()
        assert (usb_dir / UPDATE_ZIP_NAME).is_file()

        # copy_update alias with explicit .zip destination
        custom_zip = tmp_path / "share" / "custom_name.zip"
        monkeypatch.setattr(copy_update, "list_removable_drives", lambda: [])
        rc2 = copy_update.main(["--repo", str(repo), "--dest", str(custom_zip)])
        assert rc2 == 0
        assert custom_zip.is_file()

        # Auto-detect single removable drive when --dest is omitted
        auto_usb = tmp_path / "auto_usb"
        auto_usb.mkdir()
        monkeypatch.setattr(package_update, "list_removable_drives", lambda: [auto_usb])
        assert package_update.resolve_update_dest(None) == auto_usb / UPDATE_ZIP_NAME

        # Multiple removable drives without --dest exits with code 2
        monkeypatch.setattr(
            package_update, "list_removable_drives", lambda: [usb_dir, auto_usb]
        )
        with pytest.raises(SystemExit) as exc_info:
            package_update.resolve_update_dest(None)
        assert exc_info.value.code == 2


class TestExtractUpdateZip:
    """Tests for smart_locker.services.appliance.extract_update_zip."""

    def test_extract_valid_zip_normalizes_crlf_and_skips_secrets(
        self, tmp_path: Path
    ) -> None:
        """Hand-crafted zip with CRLF scripts and stray .env/DB/photos is sanitized on extract."""
        zip_file = tmp_path / UPDATE_ZIP_NAME
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("smart_locker/app.py", "# app\n")
            zf.writestr("requirements.txt", "fastapi==0.115.0\n")
            zf.writestr("deploy/install/update.sh", b"#!/bin/bash\r\necho hi\r\n")
            zf.writestr(".env.example", b"SMART_LOCKER_MAX_BORROWS=15\r\n")
            # Stray runtime files that must be skipped even if someone zipped them by hand
            zf.writestr(".env", "SMART_LOCKER_ENC_KEY=BAD\n")
            zf.writestr("smart_locker.db", "BAD_DB")
            zf.writestr("pending_cleared_pms.json", '["PM-1"]')
            zf.writestr("smart_locker/frontend/images/device1.jpg", "BAD_IMG")

        staging = tmp_path / "staging"
        result = extract_update_zip(zip_file, staging)
        assert result == staging.resolve()
        assert (staging / "smart_locker" / "app.py").is_file()
        assert (staging / "requirements.txt").is_file()
        assert b"\r\n" not in (staging / "deploy" / "install" / "update.sh").read_bytes()
        assert b"\r\n" not in (staging / ".env.example").read_bytes()
        assert not (staging / ".env").exists()
        assert not (staging / "smart_locker.db").exists()
        assert not (staging / "pending_cleared_pms.json").exists()
        assert not (staging / "smart_locker" / "frontend" / "images" / "device1.jpg").exists()

    def test_extract_unwraps_single_top_level_directory(self, tmp_path: Path) -> None:
        """A zip created with a top-level smart_locker/ wrapper directory is flattened."""
        zip_file = tmp_path / UPDATE_ZIP_NAME
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("smart_locker_release/smart_locker/app.py", "# app\n")
            zf.writestr("smart_locker_release/requirements.txt", "fastapi==0.115.0\n")

        staging = tmp_path / "staging"
        extract_update_zip(zip_file, staging)
        assert (staging / "smart_locker" / "app.py").is_file()
        assert (staging / "requirements.txt").is_file()

    @pytest.mark.parametrize(
        "unsafe_member",
        [
            "../escape.txt",
            "smart_locker/../../escape.txt",
            "/etc/passwd",
            "C:\\Windows\\win.ini",
        ],
    )
    def test_extract_rejects_zip_slip_paths(
        self, tmp_path: Path, unsafe_member: str
    ) -> None:
        """Any path traversal, absolute path, or drive-letter entry raises ValueError."""
        zip_file = tmp_path / "malicious.zip"
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("smart_locker/app.py", "# app\n")
            zf.writestr("requirements.txt", "fastapi\n")
            zf.writestr(unsafe_member, "pwned")

        with pytest.raises(ValueError, match="Unsafe|escapes"):
            extract_update_zip(zip_file, tmp_path / "staging")

    def test_extract_rejects_symlink_entries(self, tmp_path: Path) -> None:
        """Zip entries marked with POSIX S_IFLNK mode are rejected with ValueError."""
        zip_file = tmp_path / "symlink.zip"
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("smart_locker/app.py", "# app\n")
            zf.writestr("requirements.txt", "fastapi\n")
            info = zipfile.ZipInfo("smart_locker/link")
            info.external_attr = (0o120777) << 16
            zf.writestr(info, "/etc/passwd")

        with pytest.raises(ValueError, match="Symlink"):
            extract_update_zip(zip_file, tmp_path / "staging")

    def test_extract_rejects_zip_bomb_entry_count_and_size(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Archives exceeding MAX_ZIP_ENTRIES or MAX_ZIP_UNCOMPRESSED_BYTES are rejected."""
        zip_file = tmp_path / "bomb.zip"
        with zipfile.ZipFile(zip_file, "w") as zf:
            zf.writestr("smart_locker/app.py", "# app\n")
            zf.writestr("requirements.txt", "fastapi\n")
            zf.writestr("big.txt", "x" * 2048)

        monkeypatch.setattr(appliance_module, "MAX_ZIP_ENTRIES", 2)
        with pytest.raises(ValueError, match="too many entries"):
            extract_update_zip(zip_file, tmp_path / "staging_entries")

        monkeypatch.setattr(appliance_module, "MAX_ZIP_ENTRIES", 100)
        monkeypatch.setattr(appliance_module, "MAX_ZIP_UNCOMPRESSED_BYTES", 512)
        with pytest.raises(ValueError, match="exceeds limit"):
            extract_update_zip(zip_file, tmp_path / "staging_bytes")


class TestDiscoverUpdatePackage:
    """Tests for smart_locker.services.appliance.discover_update_package priority order."""

    def test_priority_order_usb_then_unmounted_then_share_then_local(
        self, tmp_path: Path
    ) -> None:
        """Discovery follows: 1. Mounted USB -> 2. Unmounted USB -> 3. CIFS Share -> 4. Local."""
        media_root = tmp_path / "media"
        mnt_root = tmp_path / "mnt"
        usb_stick = media_root / "pi" / "USBSTICK"
        usb_mnt = mnt_root / "usb0"
        unmounted_part = tmp_path / "unmounted_sda1"
        share_dir = tmp_path / "mnt_locker"
        excel_dir = tmp_path / "excel_share"
        app_dir = tmp_path / "app"

        for d in (usb_stick, usb_mnt, unmounted_part, share_dir, excel_dir, app_dir):
            d.mkdir(parents=True)

        usb_zip = usb_stick / UPDATE_ZIP_NAME
        unmounted_zip = unmounted_part / UPDATE_ZIP_NAME
        share_zip = share_dir / UPDATE_ZIP_NAME
        excel_zip = excel_dir / UPDATE_ZIP_NAME
        local_zip = app_dir / UPDATE_ZIP_NAME

        for zf in (usb_zip, unmounted_zip, share_zip, excel_zip, local_zip):
            zf.write_bytes(b"PK")

        # 1. Mounted USB wins when all exist
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == usb_zip
        )

        # /mnt/usb0 also counts as mounted USB (Priority 1)
        usb_zip.unlink()
        mnt_usb_zip = usb_mnt / UPDATE_ZIP_NAME
        mnt_usb_zip.write_bytes(b"PK")
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == mnt_usb_zip
        )

        # 2. Unmounted USB partition wins when mounted USB has no package
        mnt_usb_zip.unlink()
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == unmounted_zip
        )

        # 3. CIFS share (/mnt/locker, then dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)) wins next
        unmounted_zip.unlink()
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == share_zip
        )

        share_zip.unlink()
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == excel_zip
        )

        # 4. Local app_dir fallback
        excel_zip.unlink()
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            == local_zip
        )

        # None when nothing is present anywhere
        local_zip.unlink()
        assert (
            discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                unmounted_partition_roots=[unmounted_part],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            is None
        )


class TestMergeEnvDefaults:
    """Tests for smart_locker.services.appliance.merge_env_defaults."""

    def test_appends_only_missing_keys_and_preserves_existing_file(
        self, tmp_path: Path
    ) -> None:
        """Existing keys, values, and comments stay untouched; dev fake-reader keys are skipped."""
        env_path = tmp_path / ".env"
        example_path = tmp_path / ".env.example"

        original_env = (
            "# Operator production configuration\n"
            "SMART_LOCKER_ENC_KEY=prod_enc_key_value\n"
            "SMART_LOCKER_HMAC_KEY=prod_hmac_key_value\n"
            "SMART_LOCKER_MAX_BORROWS=5\n"
        )
        env_path.write_bytes(original_env.encode("utf-8"))

        example_path.write_text(
            "SMART_LOCKER_ENC_KEY=\n"
            "SMART_LOCKER_HMAC_KEY=\n"
            "SMART_LOCKER_MAX_BORROWS=15\n"
            "SMART_LOCKER_SESSION_TIMEOUT=120\n"
            "SMART_LOCKER_NEW_FEATURE_FLAG=true\n"
            "# SMART_LOCKER_COMMENTED_KEY=ignored\n"
            "SMART_LOCKER_FAKE_READER=1\n"
            "SMART_LOCKER_FAKE_DEFAULT_UID=040000A1\n",
            encoding="utf-8",
        )

        added = merge_env_defaults(env_path, example_path)
        assert added == ["SMART_LOCKER_SESSION_TIMEOUT", "SMART_LOCKER_NEW_FEATURE_FLAG"]

        merged_text = env_path.read_text(encoding="utf-8")
        assert merged_text.startswith(original_env)
        assert "SMART_LOCKER_ENC_KEY=prod_enc_key_value\n" in merged_text
        assert "SMART_LOCKER_HMAC_KEY=prod_hmac_key_value\n" in merged_text
        assert "SMART_LOCKER_MAX_BORROWS=5\n" in merged_text
        assert "SMART_LOCKER_SESSION_TIMEOUT=120\n" in merged_text
        assert "SMART_LOCKER_NEW_FEATURE_FLAG=true\n" in merged_text
        assert "SMART_LOCKER_FAKE_READER" not in merged_text
        assert "SMART_LOCKER_FAKE_DEFAULT_UID" not in merged_text
        assert "SMART_LOCKER_COMMENTED_KEY" not in merged_text

        # Second run is completely idempotent
        bytes_after_first = env_path.read_bytes()
        added_second = merge_env_defaults(env_path, example_path)
        assert added_second == []
        assert env_path.read_bytes() == bytes_after_first


class TestMigrateDbIdempotence:
    """Verify scripts/migrate_db.py is safe to run repeatedly during updates."""

    def test_migrate_is_idempotent_across_repeated_update_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Running migrate() twice on a database succeeds and leaves schema intact."""
        db_file = tmp_path / "smart_locker.db"
        con = sqlite3.connect(db_file)
        con.execute(
            """
            CREATE TABLE devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pm_number VARCHAR(50) NOT NULL UNIQUE,
                name VARCHAR(100) NOT NULL,
                device_type VARCHAR(50) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'available',
                current_borrower_id INTEGER
            )
            """
        )
        con.execute(
            """
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                display_name VARCHAR(100) NOT NULL,
                role VARCHAR(5) NOT NULL,
                is_active BOOLEAN NOT NULL,
                uid_hmac VARCHAR(64) NOT NULL UNIQUE,
                encrypted_card_uid TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE transaction_logs (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                device_id INTEGER NOT NULL,
                transaction_type VARCHAR(6) NOT NULL,
                timestamp DATETIME NOT NULL,
                notes TEXT,
                performed_by_id INTEGER
            )
            """
        )
        con.commit()
        con.close()

        monkeypatch.setattr(migrate_db, "DB_PATH", str(db_file))
        migrate_db.migrate()
        migrate_db.migrate()

        con = sqlite3.connect(db_file)
        dev_cols = {r[1] for r in con.execute("PRAGMA table_info(devices)").fetchall()}
        tx_cols = {
            r[1] for r in con.execute("PRAGMA table_info(transaction_logs)").fetchall()
        }
        tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        con.close()

        assert {"locker_slot", "tag_hmac", "calibration_due"} <= dev_cols
        assert {
            "user_name_snapshot",
            "device_pm_snapshot",
            "device_name_snapshot",
            "performed_by_id",
        } <= tx_cols
        assert "registrants" in tables


class TestUpdateShFunctions:
    """Bash unit tests for deploy/install/update.sh discovery, extraction, and env merge."""

    def test_update_sh_discover_update_source_zip_and_share_and_legacy(
        self, tmp_path: Path
    ) -> None:
        """Sourcing update.sh with SMART_LOCKER_UPDATE_LIB=1 discovers USB zip, CIFS zip, and legacy tree."""
        bash = _find_bash()
        media_root = tmp_path / "media"
        mnt_root = tmp_path / "mnt"
        share_dir = tmp_path / "share"
        excel_dir = tmp_path / "excel_folder"
        app_dir = tmp_path / "app"

        usb_stick = media_root / "pi" / "STICK"
        usb_mnt = mnt_root / "usb0"
        for d in (usb_stick, usb_mnt, share_dir, excel_dir, app_dir):
            d.mkdir(parents=True)

        usb_zip = usb_stick / UPDATE_ZIP_NAME
        usb_zip.write_bytes(b"PK")

        script_path = _shell_path(UPDATE_SCRIPT, bash)
        env = dict(os.environ)
        env.update(
            {
                "SMART_LOCKER_UPDATE_LIB": "1",
                "SMART_LOCKER_DIR": _shell_path(app_dir, bash),
                "SMART_LOCKER_USB_MEDIA_ROOT": _shell_path(media_root, bash),
                "SMART_LOCKER_USB_MNT_ROOT": _shell_path(mnt_root, bash),
                "SMART_LOCKER_USB_DEV_GLOB": _shell_path(tmp_path / "no_dev_*", bash),
                "SMART_LOCKER_SHARE_DIR": _shell_path(share_dir, bash),
                "SMART_LOCKER_SOURCE_EXCEL_PATH": _shell_path(
                    excel_dir / "device-list.xlsx", bash
                ),
            }
        )

        # 1. USB stick /media/pi/STICK/smart_locker_update.zip
        res = subprocess.run(
            [bash, "-c", f'source "{script_path}" && discover_update_source'],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"ZIP\t{_shell_path(usb_zip, bash)}"

        # 2. /mnt/usb0/smart_locker_update.zip
        usb_zip.unlink()
        mnt_zip = usb_mnt / UPDATE_ZIP_NAME
        mnt_zip.write_bytes(b"PK")
        res = subprocess.run(
            [bash, "-c", f'source "{script_path}" && discover_update_source'],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"ZIP\t{_shell_path(mnt_zip, bash)}"

        # 3. CIFS share /mnt/locker/smart_locker_update.zip
        mnt_zip.unlink()
        share_zip = share_dir / UPDATE_ZIP_NAME
        share_zip.write_bytes(b"PK")
        res = subprocess.run(
            [bash, "-c", f'source "{script_path}" && discover_update_source'],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"ZIP\t{_shell_path(share_zip, bash)}"

        # 4. dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)/smart_locker_update.zip
        share_zip.unlink()
        excel_zip = excel_dir / UPDATE_ZIP_NAME
        excel_zip.write_bytes(b"PK")
        res = subprocess.run(
            [bash, "-c", f'source "{script_path}" && discover_update_source'],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"ZIP\t{_shell_path(excel_zip, bash)}"

        # 5. Legacy locker-updates tree fallback
        excel_zip.unlink()
        legacy = app_dir / "locker-updates"
        (legacy / "smart_locker").mkdir(parents=True)
        (legacy / "deploy" / "install").mkdir(parents=True)
        (legacy / "smart_locker" / "app.py").write_text("# app\n", encoding="utf-8")
        (legacy / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        (legacy / "deploy" / "install" / "update.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        res = subprocess.run(
            [bash, "-c", f'source "{script_path}" && discover_update_source'],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"TREE\t{_shell_path(legacy, bash)}"

    def test_update_sh_extract_and_merge_env_functions(self, tmp_path: Path) -> None:
        """update.sh extract_zip_to_staging and merge_env_file work end-to-end under bash."""
        bash = _find_bash()
        repo = _seed_synthetic_repo(tmp_path / "repo", crlf_scripts=True)
        zip_path = package_update.build_update_zip(repo)

        app_dir = tmp_path / "app"
        staging_dir = tmp_path / "staging"
        app_dir.mkdir()
        (app_dir / ".env").write_text(
            "SMART_LOCKER_ENC_KEY=keep_me\nSMART_LOCKER_HMAC_KEY=keep_hmac\n",
            encoding="utf-8",
        )
        (app_dir / ".env.example").write_text(
            "SMART_LOCKER_ENC_KEY=\n"
            "SMART_LOCKER_HMAC_KEY=\n"
            "SMART_LOCKER_ADDED_BY_UPDATE=42\n"
            "SMART_LOCKER_FAKE_READER=1\n",
            encoding="utf-8",
        )

        script_path = _shell_path(UPDATE_SCRIPT, bash)
        env = dict(os.environ)
        env.update(
            {
                "SMART_LOCKER_UPDATE_LIB": "1",
                "SMART_LOCKER_DIR": _shell_path(REPO_ROOT, bash),
                "SMART_LOCKER_PYTHON": _shell_path(Path(sys.executable), bash),
            }
        )

        cmd = (
            f'source "{script_path}" && '
            f'extract_zip_to_staging "{_shell_path(zip_path, bash)}" "{_shell_path(staging_dir, bash)}" && '
            f'merge_env_file "{_shell_path(app_dir / ".env", bash)}" "{_shell_path(app_dir / ".env.example", bash)}"'
        )
        res = subprocess.run(
            [bash, "-c", cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert (staging_dir / "smart_locker" / "app.py").is_file()
        assert b"\r\n" not in (staging_dir / "deploy" / "install" / "update.sh").read_bytes()

        merged_env = (app_dir / ".env").read_text(encoding="utf-8")
        assert "SMART_LOCKER_ENC_KEY=keep_me" in merged_env
        assert "SMART_LOCKER_ADDED_BY_UPDATE=42" in merged_env
        assert "SMART_LOCKER_FAKE_READER" not in merged_env

    def test_python_and_bash_discovery_parity(self, tmp_path: Path) -> None:
        """appliance.discover_update_package and update.sh discover_update_source match at every tier."""
        bash = _find_bash()
        media_root = tmp_path / "media"
        mnt_root = tmp_path / "mnt"
        share_dir = tmp_path / "share"
        excel_dir = tmp_path / "excel_folder"
        app_dir = tmp_path / "app"

        usb_stick = media_root / "pi" / "STICK"
        usb_mnt = mnt_root / "usb0"
        for d in (usb_stick, usb_mnt, share_dir, excel_dir, app_dir):
            d.mkdir(parents=True)

        candidates = [
            usb_stick / UPDATE_ZIP_NAME,
            usb_mnt / UPDATE_ZIP_NAME,
            share_dir / UPDATE_ZIP_NAME,
            excel_dir / UPDATE_ZIP_NAME,
            app_dir / UPDATE_ZIP_NAME,
        ]
        for zf in candidates:
            zf.write_bytes(b"PK")

        legacy = app_dir / "locker-updates"
        (legacy / "smart_locker").mkdir(parents=True)
        (legacy / "deploy" / "install").mkdir(parents=True)
        (legacy / "smart_locker" / "app.py").write_text("# app\n", encoding="utf-8")
        (legacy / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        (legacy / "deploy" / "install" / "update.sh").write_text("#!/bin/sh\n", encoding="utf-8")

        script_path = _shell_path(UPDATE_SCRIPT, bash)
        env = dict(os.environ)
        env.update(
            {
                "SMART_LOCKER_UPDATE_LIB": "1",
                "SMART_LOCKER_DIR": _shell_path(app_dir, bash),
                "SMART_LOCKER_USB_MEDIA_ROOT": _shell_path(media_root, bash),
                "SMART_LOCKER_USB_MNT_ROOT": _shell_path(mnt_root, bash),
                "SMART_LOCKER_USB_DEV_GLOB": _shell_path(tmp_path / "no_dev_*", bash),
                "SMART_LOCKER_SHARE_DIR": _shell_path(share_dir, bash),
                "SMART_LOCKER_SOURCE_EXCEL_PATH": _shell_path(
                    excel_dir / "device-list.xlsx", bash
                ),
            }
        )

        for expected_kind, expected_path in [
            ("ZIP", usb_stick / UPDATE_ZIP_NAME),
            ("ZIP", usb_mnt / UPDATE_ZIP_NAME),
            ("ZIP", share_dir / UPDATE_ZIP_NAME),
            ("ZIP", excel_dir / UPDATE_ZIP_NAME),
            ("ZIP", app_dir / UPDATE_ZIP_NAME),
            ("TREE", legacy),
        ]:
            py_hit = discover_update_package(
                media_roots=[media_root],
                mnt_roots=[mnt_root],
                share_dir=share_dir,
                source_excel_path=excel_dir / "device-list.xlsx",
                app_dir=app_dir,
            )
            assert py_hit == expected_path

            res = subprocess.run(
                [bash, "-c", f'source "{script_path}" && discover_update_source'],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert res.returncode == 0, res.stderr
            assert res.stdout.strip() == f"{expected_kind}\t{_shell_path(expected_path, bash)}"

            if expected_kind == "ZIP":
                expected_path.unlink()

    def test_update_sh_zip_version_and_refuses_same_or_older_version_before_stop(
        self, tmp_path: Path
    ) -> None:
        """ZIP updates with equal or older VERSION exit up_to_date / failed before stopping service."""
        bash = _find_bash()
        repo = _seed_synthetic_repo(tmp_path / "repo")
        (repo / "VERSION").write_text("v1.2.0\n", encoding="utf-8")
        zip_v120 = package_update.build_update_zip(repo, tmp_path / "v120.zip")

        app_dir = tmp_path / "app"
        usb_stick = tmp_path / "media" / "pi" / "STICK"
        stubs = tmp_path / "stubs"
        for d in (app_dir / "logs", usb_stick, stubs):
            d.mkdir(parents=True)

        systemctl_log = tmp_path / "systemctl.log"
        _write_stub(
            stubs,
            "systemctl",
            f'printf "%s\\n" "$*" >> "{_shell_path(systemctl_log, bash)}"\nexit 0\n',
        )
        _write_stub(stubs, "sudo", 'exec "$@"\n')

        script_path = _shell_path(UPDATE_SCRIPT, bash)
        stub_dir = _shell_path(stubs, bash)
        bash_env = tmp_path / "bash_env.sh"
        bash_env.write_text(
            f"PATH='{stub_dir}:/usr/bin:/bin'\nexport PATH\n",
            encoding="utf-8",
            newline="\n",
        )

        # Verify zip_version reads VERSION directly from the zip
        env_lib = dict(os.environ)
        env_lib.update(
            {
                "MSYS": "winsymlinks:sys",
                "SMART_LOCKER_UPDATE_LIB": "1",
                "SMART_LOCKER_DIR": _shell_path(REPO_ROOT, bash),
                "SMART_LOCKER_PYTHON": _shell_path(Path(sys.executable), bash),
            }
        )
        res_ver = subprocess.run(
            [
                bash,
                "-c",
                f'source "{script_path}" && zip_version "{_shell_path(zip_v120, bash)}"',
            ],
            env=env_lib,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res_ver.returncode == 0, res_ver.stderr
        assert res_ver.stdout.strip() == "v1.2.0"

        # Place v1.2.0 zip on USB
        (usb_stick / UPDATE_ZIP_NAME).write_bytes(zip_v120.read_bytes())

        run_env = dict(os.environ)
        run_env.update(
            {
                "MSYS": "winsymlinks:sys",
                "PATH": f"{stub_dir}:/usr/bin:/bin",
                "BASH_ENV": _shell_path(bash_env, bash),
                "PYTHONPATH": str(REPO_ROOT),
                "SMART_LOCKER_DIR": _shell_path(app_dir, bash),
                "SMART_LOCKER_PYTHON": _shell_path(Path(sys.executable), bash),
                "SMART_LOCKER_USB_MEDIA_ROOT": _shell_path(tmp_path / "media", bash),
                "SMART_LOCKER_USB_MNT_ROOT": _shell_path(tmp_path / "mnt", bash),
                "SMART_LOCKER_USB_DEV_GLOB": _shell_path(tmp_path / "no_dev_*", bash),
                "SMART_LOCKER_SHARE_DIR": _shell_path(tmp_path / "share", bash),
            }
        )

        # Case 1: Same version (v1.2.0 == v1.2.0) -> exit 0, state="up_to_date", no systemctl stop
        (app_dir / "VERSION").write_text("v1.2.0\n", encoding="utf-8")
        res_same = subprocess.run(
            [bash, script_path],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res_same.returncode == 0, res_same.stderr
        status_same = json.loads(
            (app_dir / "logs" / "update-status.json").read_text(encoding="utf-8")
        )
        assert status_same["state"] == "up_to_date"
        if systemctl_log.exists():
            assert "stop" not in systemctl_log.read_text(encoding="utf-8")
        assert list((app_dir / "backups").glob("*")) == []

        # Case 2: Older version (v1.2.0 < v2.0.0) -> exit 1, state="failed", no systemctl stop
        (app_dir / "VERSION").write_text("v2.0.0\n", encoding="utf-8")
        res_older = subprocess.run(
            [bash, script_path],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res_older.returncode == 1
        status_older = json.loads(
            (app_dir / "logs" / "update-status.json").read_text(encoding="utf-8")
        )
        assert status_older["state"] == "failed"
        assert "older than" in status_older["message"]
        if systemctl_log.exists():
            assert "stop" not in systemctl_log.read_text(encoding="utf-8")
        assert list((app_dir / "backups").glob("*")) == []

        # Also verify safe_copy_to_local_zip atomically replaces any planted symlink at
        # $LOCAL_ZIP (both symlink-to-file and symlink-to-directory) and never touches
        # a symlinked backups/ directory or its target mode.
        victim = tmp_path / "victim.txt"
        victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
        victim_dir = tmp_path / "victim_dir"
        victim_dir.mkdir()
        planted_backups_target = tmp_path / "planted_backups_target"
        planted_backups_target.mkdir()
        res_safe = subprocess.run(
            [
                bash,
                "-c",
                (
                    f'chmod 700 "{_shell_path(planted_backups_target, bash)}" && '
                    f'before_mode="$(stat -c %a "{_shell_path(planted_backups_target, bash)}")" && '
                    f'rm -rf "{_shell_path(app_dir / "backups", bash)}" && '
                    f'ln -s "{_shell_path(planted_backups_target, bash)}" "{_shell_path(app_dir / "backups", bash)}" && '
                    f'source "{script_path}" && '
                    f'ln -sf "{_shell_path(victim, bash)}" "$LOCAL_ZIP" && '
                    f'safe_copy_to_local_zip "{_shell_path(zip_v120, bash)}" && '
                    f'[ ! -L "$LOCAL_ZIP" ] && [ -f "$LOCAL_ZIP" ] && '
                    f'rm -f "$LOCAL_ZIP" && '
                    f'ln -s "{_shell_path(victim_dir, bash)}" "$LOCAL_ZIP" && '
                    f'safe_copy_to_local_zip "{_shell_path(zip_v120, bash)}" && '
                    f'[ ! -L "$LOCAL_ZIP" ] && [ -f "$LOCAL_ZIP" ] && '
                    f'after_mode="$(stat -c %a "{_shell_path(planted_backups_target, bash)}")" && '
                    f'[ "$before_mode" = "$after_mode" ]'
                ),
            ],
            env={
                **env_lib,
                "SMART_LOCKER_DIR": _shell_path(app_dir, bash),
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res_safe.returncode == 0, res_safe.stderr
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"
        assert list(victim_dir.iterdir()) == []
        assert (app_dir / UPDATE_ZIP_NAME).is_file()
        assert list(app_dir.glob(".local-zip.*")) == []
        assert list(planted_backups_target.glob("*")) == []
        assert list(planted_backups_target.glob(".*")) == []

        # And running update.sh while $BACKUP_DIR is still a symlink exits 2 and writes failed status
        res_symlink_backups = subprocess.run(
            [bash, script_path],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res_symlink_backups.returncode == 2
        status_symlink_backups = json.loads(
            (app_dir / "logs" / "update-status.json").read_text(encoding="utf-8")
        )
        assert status_symlink_backups["state"] == "failed"
        assert "symlink" in status_symlink_backups["message"]
