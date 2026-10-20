"""
File: bootstrap_dev.py
Description: Local development bootstrap script. Generates encryption keys,
             creates .env if missing, initializes SQLite database tables,
             creates default sample devices, and seeds preset fake-reader
             NFC cards and tags idempotently.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.bootstrap_dev [--check]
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


def ensure_env(repo_root: Path) -> None:
    """Ensure .env exists with required keys and fake-reader configuration.

    If .env does not exist, copies the template from .env.example, generates
    two random 32-byte base64 keys for SMART_LOCKER_ENC_KEY and
    SMART_LOCKER_HMAC_KEY, ensures SMART_LOCKER_FAKE_READER=1 is enabled,
    and writes .env.

    If .env already exists, checks if SMART_LOCKER_ENC_KEY or
    SMART_LOCKER_HMAC_KEY is empty or missing, populates generated keys if so,
    and ensures SMART_LOCKER_FAKE_READER is set in os.environ.

    Args:
        repo_root: Path to the repository root directory.
    """
    env_path = repo_root / ".env"
    env_example_path = repo_root / ".env.example"

    if not env_path.exists():
        if env_example_path.exists():
            content = env_example_path.read_text(encoding="utf-8")
        else:
            content = ""

        enc_key = _generate_key()
        hmac_key = _generate_key()

        if re.search(r"^SMART_LOCKER_ENC_KEY[ \t]*=.*$", content, flags=re.MULTILINE):
            content = re.sub(
                r"^SMART_LOCKER_ENC_KEY[ \t]*=.*$",
                f"SMART_LOCKER_ENC_KEY={enc_key}",
                content,
                flags=re.MULTILINE,
            )
        else:
            content += f"\nSMART_LOCKER_ENC_KEY={enc_key}\n"

        if re.search(r"^SMART_LOCKER_HMAC_KEY[ \t]*=.*$", content, flags=re.MULTILINE):
            content = re.sub(
                r"^SMART_LOCKER_HMAC_KEY[ \t]*=.*$",
                f"SMART_LOCKER_HMAC_KEY={hmac_key}",
                content,
                flags=re.MULTILINE,
            )
        else:
            content += f"\nSMART_LOCKER_HMAC_KEY={hmac_key}\n"

        # Ensure SMART_LOCKER_FAKE_READER=1 is present
        if re.search(r"^#[ \t]*SMART_LOCKER_FAKE_READER[ \t]*=.*$", content, flags=re.MULTILINE):
            content = re.sub(
                r"^#[ \t]*SMART_LOCKER_FAKE_READER[ \t]*=.*$",
                "SMART_LOCKER_FAKE_READER=1",
                content,
                flags=re.MULTILINE,
            )
        elif re.search(r"^SMART_LOCKER_FAKE_READER[ \t]*=.*$", content, flags=re.MULTILINE):
            content = re.sub(
                r"^SMART_LOCKER_FAKE_READER[ \t]*=.*$",
                "SMART_LOCKER_FAKE_READER=1",
                content,
                flags=re.MULTILINE,
            )
        else:
            content += "\nSMART_LOCKER_FAKE_READER=1\n"

        env_path.write_text(content, encoding="utf-8")
        print(f"Created {env_path.name} from .env.example with generated keys and fake reader enabled.")
        os.environ["SMART_LOCKER_ENC_KEY"] = enc_key
        os.environ["SMART_LOCKER_HMAC_KEY"] = hmac_key
        os.environ["SMART_LOCKER_FAKE_READER"] = "1"
    else:
        content = env_path.read_text(encoding="utf-8")
        modified = False

        enc_match = re.search(r"^SMART_LOCKER_ENC_KEY[ \t]*=[ \t]*(.*)$", content, flags=re.MULTILINE)
        if enc_match:
            if not enc_match.group(1).strip():
                enc_key = _generate_key()
                content = re.sub(
                    r"^SMART_LOCKER_ENC_KEY[ \t]*=.*$",
                    f"SMART_LOCKER_ENC_KEY={enc_key}",
                    content,
                    flags=re.MULTILINE,
                )
                modified = True
                os.environ["SMART_LOCKER_ENC_KEY"] = enc_key
                print("Generated and populated SMART_LOCKER_ENC_KEY in .env.")
            else:
                os.environ.setdefault("SMART_LOCKER_ENC_KEY", enc_match.group(1).strip())
        else:
            enc_key = _generate_key()
            content += f"\nSMART_LOCKER_ENC_KEY={enc_key}\n"
            modified = True
            os.environ["SMART_LOCKER_ENC_KEY"] = enc_key
            print("Added SMART_LOCKER_ENC_KEY to .env.")

        hmac_match = re.search(r"^SMART_LOCKER_HMAC_KEY[ \t]*=[ \t]*(.*)$", content, flags=re.MULTILINE)
        if hmac_match:
            if not hmac_match.group(1).strip():
                hmac_key = _generate_key()
                content = re.sub(
                    r"^SMART_LOCKER_HMAC_KEY[ \t]*=.*$",
                    f"SMART_LOCKER_HMAC_KEY={hmac_key}",
                    content,
                    flags=re.MULTILINE,
                )
                modified = True
                os.environ["SMART_LOCKER_HMAC_KEY"] = hmac_key
                print("Generated and populated SMART_LOCKER_HMAC_KEY in .env.")
            else:
                os.environ.setdefault("SMART_LOCKER_HMAC_KEY", hmac_match.group(1).strip())
        else:
            hmac_key = _generate_key()
            content += f"\nSMART_LOCKER_HMAC_KEY={hmac_key}\n"
            modified = True
            os.environ["SMART_LOCKER_HMAC_KEY"] = hmac_key
            print("Added SMART_LOCKER_HMAC_KEY to .env.")

        if modified:
            env_path.write_text(content, encoding="utf-8")

        os.environ.setdefault("SMART_LOCKER_FAKE_READER", "1")

    # Reload dotenv so any other settings are active
    from dotenv import load_dotenv

    load_dotenv(env_path, override=True)
    os.environ.setdefault("SMART_LOCKER_FAKE_READER", "1")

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
    """
    print("Bootstrapping Smart Locker local development environment...")
    ensure_env(repo_root)

    from config.logging_config import setup_logging
    from smart_locker.database.engine import init_db

    setup_logging()
    init_db()
    print("Database tables initialized.")

    ensure_sample_devices()
    seed_preset_cards_and_tags()

    print("\nDevelopment environment bootstrap completed successfully.")
    print("Start the server with: python -m smart_locker.app")
    return 0


def run_check(repo_root: Path) -> int:
    """Verify dependencies and print status without mutating any files.

    Args:
        repo_root: Path to the repository root directory.

    Returns:
        0 if imports succeed, 1 if imports fail.
    """
    print("=== Smart Locker Development Environment Check ===")
    all_ready = True

    # Check dependencies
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

    # Check .env
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("[PENDING] .env file not found (will be created during bootstrap).")
        all_ready = False
    else:
        print("[OK] .env file exists.")
        content = env_path.read_text(encoding="utf-8")
        enc_m = re.search(r"^SMART_LOCKER_ENC_KEY[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)
        hmac_m = re.search(r"^SMART_LOCKER_HMAC_KEY[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)
        fake_m = re.search(r"^SMART_LOCKER_FAKE_READER[ \t]*=[ \t]*(\S+)", content, flags=re.MULTILINE)

        if enc_m and hmac_m:
            print("[OK] Encryption and HMAC keys configured.")
        else:
            print("[PENDING] SMART_LOCKER_ENC_KEY or SMART_LOCKER_HMAC_KEY empty (will be generated).")
            all_ready = False

        if (fake_m and fake_m.group(1).lower() in {"1", "true", "yes", "on"}) or (
            os.getenv("SMART_LOCKER_FAKE_READER", "").lower() in {"1", "true", "yes", "on"}
        ):
            print("[OK] SMART_LOCKER_FAKE_READER is enabled.")
        else:
            print("[INFO] SMART_LOCKER_FAKE_READER not enabled (will default to 1 for dev).")

    # Check database and seeded data
    try:
        from scripts import seed_fake_nfc
        from smart_locker.database.engine import get_session
        from smart_locker.database.repositories import DeviceRepository, UserRepository
        from smart_locker.security.hashing import compute_uid_hmac
        from smart_locker.security.key_manager import key_manager

        with get_session() as session:
            devices_found = [
                DeviceRepository.find_by_pm(session, pm)
                for pm in seed_fake_nfc.DEFAULT_PMS
            ]
            if all(d is not None for d in devices_found):
                print(f"[OK] Sample devices exist ({', '.join(seed_fake_nfc.DEFAULT_PMS)}).")
            else:
                missing = [pm for pm, d in zip(seed_fake_nfc.DEFAULT_PMS, devices_found) if d is None]
                print(f"[PENDING] Missing sample devices: {', '.join(missing)} (will be created).")
                all_ready = False

            try:
                hmac_key = key_manager.hmac_key
                users_found = [
                    UserRepository.find_by_uid_hmac(session, compute_uid_hmac(uid, hmac_key))
                    for uid in seed_fake_nfc.FAKE_CARD_UIDS
                ]
                if all(u is not None for u in users_found):
                    print("[OK] Preset fake work cards are enrolled.")
                else:
                    print("[PENDING] Preset fake work cards not yet enrolled.")
                    all_ready = False
            except Exception:
                print("[INFO] Cryptographic keys not loaded yet; cannot verify enrolled cards.")
                all_ready = False
    except Exception as exc:
        print(f"[PENDING] Database status: {exc} (tables will be initialized during bootstrap).")
        all_ready = False

    if all_ready:
        print("\nStatus: Ready for local development.")
    else:
        print("\nStatus: Pending bootstrap. Run 'python -m scripts.bootstrap_dev' to complete setup.")

    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse CLI options and run dev bootstrap or check.

    Args:
        argv: Optional argument list (defaults to sys.argv[1:]).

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

    repo_root = Path(__file__).resolve().parent.parent

    if args.check:
        return run_check(repo_root)

    return bootstrap(repo_root)


if __name__ == "__main__":
    sys.exit(main())
