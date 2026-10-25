"""
File: bootstrap_dev.py
Description: Local development bootstrap script. Generates encryption keys,
             creates .env if missing, initializes SQLite database tables,
             creates default sample devices, and seeds preset fake-reader
             NFC cards and tags idempotently.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.bootstrap_dev [--check]
       The fake reader is only auto-enabled when a new .env is created from
       .env.example; an existing .env is never modified to enable it, and
       bootstrap refuses to run when it is not enabled or when the DB path
       is under the production appliance home (/home/locker/).
"""

import argparse
import base64
import os
import re
import sys
from pathlib import Path
from typing import Any

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_SAMPLE_DEVICES: list[dict[str, Any]] = [
    {
        "pm_number": "PM-001",
        "name": "Digital Multimeter Fluke 87V",
        "device_type": "Multimeter",
        "locker_slot": 1,
    },
    {
        "pm_number": "PM-002",
        "name": "Oscilloscope Tektronix TDS2024B",
        "device_type": "Oscilloscope",
        "locker_slot": 2,
    },
    {
        "pm_number": "PM-003",
        "name": "Soldering Station Weller WT1010",
        "device_type": "Tool",
        "locker_slot": 3,
    },
]


def _generate_key() -> str:
    """Generate a random 32-byte key encoded as base64.

    Returns:
        Base64-encoded 32-byte key string.
    """
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _ensure_key_in_content(content: str, key_name: str) -> tuple[str, str, bool]:
    """Ensure ``key_name`` has a non-empty value in ``.env`` content.

    Args:
        content: Raw text of the ``.env`` file.
        key_name: Environment variable name (e.g. ``SMART_LOCKER_ENC_KEY``).

    Returns:
        Tuple of ``(updated_content, key_value, was_modified)``.
    """
    pattern = rf"^{re.escape(key_name)}[ \t]*=[ \t]*(.*)$"
    match = re.search(pattern, content, flags=re.MULTILINE)
    if match:
        existing_val = match.group(1).strip()
        if existing_val:
            return content, existing_val, False
        generated = _generate_key()
        content = re.sub(
            pattern,
            f"{key_name}={generated}",
            content,
            flags=re.MULTILINE,
        )
        print(f"Generated and populated {key_name} in .env.")
        return content, generated, True

    generated = _generate_key()
    if content and not content.endswith("\n"):
        content += "\n"
    content += f"{key_name}={generated}\n"
    print(f"Added {key_name} to .env.")
    return content, generated, True


def _ensure_fake_reader_in_content(
    content: str,
    *,
    allow_auto_enable: bool = True,
) -> tuple[str, str, bool]:
    """Ensure ``SMART_LOCKER_FAKE_READER`` is configured in ``.env`` content.

    If ``SMART_LOCKER_FAKE_READER`` is already actively set to a non-empty
    value (including an explicit ``0``), the line is left untouched.

    When ``allow_auto_enable`` is True (a brand-new ``.env`` created from
    ``.env.example``), a missing, empty, or commented-out line is populated
    with ``SMART_LOCKER_FAKE_READER=1``.

    When ``allow_auto_enable`` is False (an ``.env`` that already existed on
    disk), the content is never modified: a missing, empty, or commented-out
    key yields ``("", False)`` so callers must refuse instead of silently
    enabling the simulated reader (production ``.env`` files such as
    ``deploy/.env.pi.example`` rely on the key being unset).

    Args:
        content: Raw text of the ``.env`` file.
        allow_auto_enable: Whether the fake reader may be auto-enabled
            (only safe for a freshly created dev ``.env``).

    Returns:
        Tuple of ``(updated_content, fake_reader_value, was_modified)``.
    """
    active_match = re.search(
        r"^SMART_LOCKER_FAKE_READER[ \t]*=[ \t]*(.*)$",
        content,
        flags=re.MULTILINE,
    )
    if active_match:
        val = active_match.group(1).strip()
        if val:
            return content, val, False
        if not allow_auto_enable:
            return content, "", False
        content = re.sub(
            r"^SMART_LOCKER_FAKE_READER[ \t]*=.*$",
            "SMART_LOCKER_FAKE_READER=1",
            content,
            flags=re.MULTILINE,
        )
        return content, "1", True

    if not allow_auto_enable:
        return content, "", False

    if re.search(r"^#[ \t]*SMART_LOCKER_FAKE_READER[ \t]*=.*$", content, flags=re.MULTILINE):
        content = re.sub(
            r"^#[ \t]*SMART_LOCKER_FAKE_READER[ \t]*=.*$",
            "SMART_LOCKER_FAKE_READER=1",
            content,
            flags=re.MULTILINE,
        )
        return content, "1", True

    if content and not content.endswith("\n"):
        content += "\n"
    content += "SMART_LOCKER_FAKE_READER=1\n"
    return content, "1", True


def _resolve_db_path(repo_root: Path) -> Path:
    """Resolve the target SQLite file path without creating the file.

    Checks ``os.environ["SMART_LOCKER_DB_PATH"]``, then ``repo_root / ".env"``,
    and finally defaults to ``repo_root / "smart_locker.db"``.

    Args:
        repo_root: Path to the repository root directory.

    Returns:
        Resolved Path to the SQLite database file.
    """
    env_db = os.environ.get("SMART_LOCKER_DB_PATH", "").strip()
    if not env_db:
        env_path = repo_root / ".env"
        if env_path.exists():
            content = env_path.read_text(encoding="utf-8")
            db_match = re.search(
                r"^SMART_LOCKER_DB_PATH[ \t]*=[ \t]*(\S+)",
                content,
                flags=re.MULTILINE,
            )
            if db_match:
                env_db = db_match.group(1).strip()

    if not env_db:
        return repo_root / "smart_locker.db"

    candidate = Path(env_db)
    if not candidate.is_absolute():
        return repo_root / candidate
    return candidate


def ensure_env(repo_root: Path) -> None:
    """Ensure .env exists with required keys and fake-reader configuration.

    If .env does not exist, copies the template from .env.example, generates
    two random 32-byte base64 keys for SMART_LOCKER_ENC_KEY and
    SMART_LOCKER_HMAC_KEY, enables SMART_LOCKER_FAKE_READER=1 (dev only),
    and writes .env.

    If .env already exists, checks if SMART_LOCKER_ENC_KEY or
    SMART_LOCKER_HMAC_KEY is empty or missing and populates generated keys
    if so. It never enables SMART_LOCKER_FAKE_READER by itself: an explicit
    value (including 0) is preserved, and a missing, empty, or commented-out
    key is left untouched, so bootstrap refuses rather than switching a
    production .env (which relies on the key being unset) to the simulated
    reader.

    Args:
        repo_root: Path to the repository root directory.
    """
    env_path = repo_root / ".env"
    env_example_path = repo_root / ".env.example"

    created = not env_path.exists()
    if created:
        content = (
            env_example_path.read_text(encoding="utf-8")
            if env_example_path.exists()
            else ""
        )
    else:
        content = env_path.read_text(encoding="utf-8")

    content, enc_key, mod_enc = _ensure_key_in_content(content, "SMART_LOCKER_ENC_KEY")
    content, hmac_key, mod_hmac = _ensure_key_in_content(content, "SMART_LOCKER_HMAC_KEY")
    content, fake_val, mod_fake = _ensure_fake_reader_in_content(content, allow_auto_enable=created)
    if not created and not fake_val:
        print(
            "NOTE: SMART_LOCKER_FAKE_READER is not set in the existing .env; "
            "leaving it untouched (bootstrap_dev will refuse to seed)."
        )

    if created or mod_enc or mod_hmac or mod_fake:
        env_path.write_text(content, encoding="utf-8")
        if created:
            print(
                f"Created {env_path.name} from .env.example with generated keys "
                "and fake reader enabled."
            )

    os.environ["SMART_LOCKER_ENC_KEY"] = enc_key
    os.environ["SMART_LOCKER_HMAC_KEY"] = hmac_key
    # Mirror the .env state into the process environment ("" when an existing
    # .env lacks the key) so fake_reader_enabled() cannot observe a stale
    # truthy value from the caller's shell instead of the .env contents.
    os.environ["SMART_LOCKER_FAKE_READER"] = fake_val

    from dotenv import load_dotenv

    load_dotenv(env_path, override=True)

    # Invalidate key manager cached keys if already loaded
    from smart_locker.security.key_manager import key_manager

    key_manager._enc_key = None
    key_manager._hmac_key = None


def ensure_sample_devices() -> None:
    """Ensure the 3 default sample devices exist in SQLite.

    Idempotently creates PM-001, PM-002, and PM-003 if they do not
    already exist, ensuring preset fake-reader tags can be bound.
    """
    from smart_locker.database.engine import get_session
    from smart_locker.database.repositories import DeviceRepository

    with get_session() as session:
        for dev in DEFAULT_SAMPLE_DEVICES:
            existing = DeviceRepository.find_by_pm(session, dev["pm_number"])
            if existing is None:
                DeviceRepository.create(
                    session=session,
                    name=dev["name"],
                    device_type=dev["device_type"],
                    pm_number=dev["pm_number"],
                    locker_slot=dev["locker_slot"],
                )
                print(f"Created sample device: {dev['pm_number']} ({dev['name']})")
            else:
                print(f"Sample device {dev['pm_number']} already exists.")


def seed_preset_cards_and_tags() -> None:
    """Seed the preset fake-reader cards and device tags idempotently.

    Enrolls the 3 default work cards (keys 1/2/3) and binds the 3 default
    device tags (keys A/S/D) to PM-001, PM-002, and PM-003.
    """
    from scripts import seed_fake_nfc

    seed_fake_nfc.seed(
        seed_fake_nfc.DEFAULT_NAMES,
        seed_fake_nfc.DEFAULT_ROLES,
        seed_fake_nfc.DEFAULT_PMS,
    )


def bootstrap(repo_root: Path) -> int:
    """Perform the full local development bootstrap.

    Args:
        repo_root: Path to the repository root directory.

    Returns:
        0 on success.

    Raises:
        RuntimeError: When SMART_LOCKER_FAKE_READER is not enabled (explicitly
            disabled, or unset/empty/commented out in an existing .env).
    """
    print("Bootstrapping Smart Locker local development environment...")
    ensure_env(repo_root)

    from smart_locker.nfc.factory import fake_reader_enabled

    if not fake_reader_enabled():
        raise RuntimeError(
            "Refusing to run bootstrap_dev: SMART_LOCKER_FAKE_READER is not "
            "enabled. bootstrap_dev seeds the simulated reader's preset cards "
            "(including the Fake Admin card, whose UIDs are public in this "
            "repo) and sample devices, so it never enables the fake reader in "
            "an existing .env. For local development, add the line "
            "'SMART_LOCKER_FAKE_READER=1' to your .env file and rerun. Never "
            "enable the fake reader on the production appliance."
        )

    from config.logging_config import setup_logging
    from smart_locker.database import engine as engine_mod
    from smart_locker.database.engine import init_db

    setup_logging()
    if engine_mod._engine is None:
        db_path = _resolve_db_path(repo_root)
        init_db(f"sqlite:///{db_path}")
    else:
        init_db()
    print("Database tables initialized.")

    ensure_sample_devices()
    seed_preset_cards_and_tags()

    print("\nDevelopment environment bootstrap completed successfully.")
    print("Start the server with: python -m smart_locker.app")
    return 0


def _check_env_status(repo_root: Path) -> tuple[bool, bytes | None]:
    """Inspect .env readiness without modifying files or os.environ.

    Args:
        repo_root: Path to the repository root directory.

    Returns:
        Tuple of ``(env_ready, hmac_key_bytes_or_none)``.
    """
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("[PENDING] .env file not found (will be created during bootstrap).")
        return False, None

    print("[OK] .env file exists.")
    content = env_path.read_text(encoding="utf-8")
    enc_m = re.search(r"^SMART_LOCKER_ENC_KEY[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)
    hmac_m = re.search(r"^SMART_LOCKER_HMAC_KEY[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)
    fake_m = re.search(r"^SMART_LOCKER_FAKE_READER[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)

    env_ready = True
    hmac_bytes: bytes | None = None
    if enc_m and hmac_m:
        print("[OK] Encryption and HMAC keys configured.")
        try:
            hmac_bytes = base64.b64decode(hmac_m.group(1).strip())
        except Exception:
            hmac_bytes = None
    else:
        print("[PENDING] SMART_LOCKER_ENC_KEY or SMART_LOCKER_HMAC_KEY empty (will be generated).")
        env_ready = False

    if (fake_m and fake_m.group(1).lower() in {"1", "true", "yes", "on"}) or (
        os.getenv("SMART_LOCKER_FAKE_READER", "").lower() in {"1", "true", "yes", "on"}
    ):
        print("[OK] SMART_LOCKER_FAKE_READER is enabled.")
    else:
        print(
            "[INFO] SMART_LOCKER_FAKE_READER is not enabled. bootstrap_dev "
            "only enables it when creating a new .env; for local development "
            "add SMART_LOCKER_FAKE_READER=1 to .env yourself."
        )

    return env_ready, hmac_bytes


def _check_db_status(repo_root: Path, hmac_bytes: bytes | None) -> bool:
    """Inspect SQLite readiness without creating or mutating the database file.

    Args:
        repo_root: Path to the repository root directory.
        hmac_bytes: Decoded HMAC key bytes from ``.env`` if available.

    Returns:
        True if tables, sample devices, and preset fake cards exist.
    """
    db_path = _resolve_db_path(repo_root)
    if not db_path.exists():
        print(f"[PENDING] Database tables: {db_path.name} does not exist yet.")
        print("[PENDING] Sample devices: database not initialized.")
        print("[PENDING] Preset fake NFC cards: database not initialized.")
        return False

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from scripts import seed_fake_nfc
    from smart_locker.database.repositories import DeviceRepository, UserRepository
    from smart_locker.security.hashing import compute_uid_hmac

    db_ready = True
    check_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        echo=False,
    )
    SessionLocal = sessionmaker(bind=check_engine, expire_on_commit=False)
    try:
        with SessionLocal() as session:
            devices_found = [
                DeviceRepository.find_by_pm(session, pm)
                for pm in seed_fake_nfc.DEFAULT_PMS
            ]
            print("[OK] Database tables initialized.")
            if all(d is not None for d in devices_found):
                print(f"[OK] Sample devices exist ({', '.join(seed_fake_nfc.DEFAULT_PMS)}).")
            else:
                missing = [
                    pm
                    for pm, d in zip(
                        seed_fake_nfc.DEFAULT_PMS, devices_found, strict=True
                    )
                    if d is None
                ]
                print(f"[PENDING] Missing sample devices: {', '.join(missing)} (will be created).")
                db_ready = False

            if hmac_bytes is not None and len(hmac_bytes) == 32:
                users_found = [
                    UserRepository.find_by_uid_hmac(
                        session, compute_uid_hmac(uid, hmac_bytes)
                    )
                    for uid in seed_fake_nfc.FAKE_CARD_UIDS
                ]
                if all(u is not None for u in users_found):
                    print("[OK] Preset fake work cards are enrolled.")
                else:
                    print("[PENDING] Preset fake work cards not yet enrolled.")
                    db_ready = False
            else:
                print("[PENDING] Cryptographic keys not loaded yet; cannot verify enrolled cards.")
                db_ready = False
    except Exception as exc:
        print(f"[PENDING] Database status: {exc} (tables will be initialized during bootstrap).")
        db_ready = False
    finally:
        check_engine.dispose()

    return db_ready


def run_check(repo_root: Path) -> int:
    """Verify dependencies and print status without mutating any files.

    Args:
        repo_root: Path to the repository root directory.

    Returns:
        0 if the environment is fully bootstrapped and ready, 1 otherwise.
    """
    print("=== Smart Locker Development Environment Check ===")

    try:
        import dotenv  # noqa: F401
        import fastapi  # noqa: F401
        import sqlalchemy  # noqa: F401
        import uvicorn  # noqa: F401

        import smart_locker.app  # noqa: F401

        print("[OK] Core Python dependencies and smart_locker package imported.")
    except ImportError as exc:
        print(f"[FAIL] Missing dependency: {exc}")
        return 1

    env_ready, hmac_bytes = _check_env_status(repo_root)
    db_ready = _check_db_status(repo_root, hmac_bytes)
    all_ready = env_ready and db_ready

    if all_ready:
        print("\nStatus: Ready for local development.")
        return 0

    print("\nStatus: Pending bootstrap. Run 'python -m scripts.bootstrap_dev' to complete setup.")
    return 1


def main(argv: list[str] | None = None, repo_root: Path | None = None) -> int:
    """Parse CLI options and run dev bootstrap or check.

    Args:
        argv: Optional argument list (defaults to sys.argv[1:]).
        repo_root: Optional repository root override (defaults to project root).

    Returns:
        Exit code: 0 on success, non-zero on error.
    """
    parser = argparse.ArgumentParser(
        description="Single-command local development bootstrap for Smart Locker.",
        epilog="Idempotently sets up .env, SQLite schema, sample devices, and "
               "fake-reader preset NFC cards and tags.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify imports and inspect configuration status without mutating files.",
    )
    args = parser.parse_args(argv)

    root = repo_root if repo_root is not None else Path(__file__).resolve().parent.parent

    if args.check:
        return run_check(root)

    # Production appliance guard: never mutate .env or the database when the
    # resolved DB path lives under the Pi appliance home (deploy/.env.pi.example
    # points SMART_LOCKER_DB_PATH at /home/locker/smart_locker/).
    db_path = _resolve_db_path(root)
    if db_path.resolve().as_posix().startswith("/home/locker/"):
        print(
            "ERROR: Refusing to run bootstrap_dev against production appliance path /home/locker/.",
            file=sys.stderr,
        )
        return 1

    try:
        return bootstrap(root)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
