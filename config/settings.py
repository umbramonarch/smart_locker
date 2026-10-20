"""
File: settings.py
Description: Central configuration and path constants for the Smart Locker system.
             Loads environment variables via python-dotenv, sets defaults, and
             exposes typed settings for all modules.
Project: config
Notes: Requires a .env file with SMART_LOCKER_ENC_KEY and SMART_LOCKER_HMAC_KEY
       at minimum. See .env.example for the full list of variables.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Load .env file so all os.getenv() calls below pick up user-defined overrides
load_dotenv()

# Project root directory — used as the base for relative file paths
BASE_DIR = Path(__file__).resolve().parent.parent

# --- Database ---
# Absolute path to the SQLite database file
DB_PATH = os.getenv("SMART_LOCKER_DB_PATH", str(BASE_DIR / "smart_locker.db"))
# SQLAlchemy connection string derived from DB_PATH
DATABASE_URL = f"sqlite:///{DB_PATH}"

# --- NFC Reader ---
# Substring matched against connected reader names to auto-select the correct device
READER_NAME_FILTER = os.getenv("SMART_LOCKER_READER_NAME", "ACR1252")
# pyscard CardMonitor polling interval in milliseconds (500 ms balances responsiveness and CPU)
CARD_POLL_INTERVAL_MS = 500


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    """Parse an integer env var; fall back to ``default`` on a bad value.

    Args:
        name: Environment variable name.
        default: Used when unset, empty, or not an integer.
        minimum: If set, clamp the parsed value up to this floor.

    Returns:
        Parsed integer, or ``default`` (then clamped).
    """
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        value = default
    else:
        try:
            value = int(str(raw).strip())
        except ValueError:
            logger.warning(
                "Invalid %s=%r — using %s.", name, raw, default
            )
            value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


# --- Session ---
# Idle timeout in seconds — session is silently ended after this period of inactivity
SESSION_TIMEOUT_SECONDS = _env_int("SMART_LOCKER_SESSION_TIMEOUT", 120, minimum=1)
_INITIAL_SESSION_TIMEOUT_SECONDS: int = SESSION_TIMEOUT_SECONDS

# Seconds an armed device-tag bind stays valid before it expires
PENDING_BIND_TTL_SECONDS = _env_int("SMART_LOCKER_PENDING_BIND_TTL", 60, minimum=1)
_INITIAL_PENDING_BIND_TTL_SECONDS: int = PENDING_BIND_TTL_SECONDS

# --- Borrow limit ---
# Maximum number of devices a single user may borrow concurrently
MAX_BORROWS = _env_int("SMART_LOCKER_MAX_BORROWS", 5, minimum=1)
_INITIAL_MAX_BORROWS: int = MAX_BORROWS

# --- Locker slots ---
# Slots always shown on the kiosk cabinet grid, even when empty.
DEFAULT_VISIBLE_SLOTS = _env_int("SMART_LOCKER_MIN_SLOTS", 12, minimum=1)

# Cabinet slot picker and Register Device / change-slot API upper bound.
MAX_LOCKER_SLOT = _env_int("SMART_LOCKER_MAX_LOCKER_SLOT", 48, minimum=1)

# --- Calibration / labels ---
# Days before the calibration date that the due-soon badge appears.
CALIBRATION_WARN_DAYS = _env_int("SMART_LOCKER_CALIBRATION_WARN_DAYS", 14, minimum=0)

# Kiosk/dashboard noun for the locker join key.
ASSET_LABEL = (os.getenv("SMART_LOCKER_ASSET_LABEL") or "PM number").strip() or "PM number"


# Getters re-read the environment on each call so tests can setenv without a
# module reload. The constants above are import-time snapshots.


def max_borrows() -> int:
    """Maximum concurrent borrows per user.

    Returns:
        ``SMART_LOCKER_MAX_BORROWS`` clamped at 1, or 5.
    """
    if MAX_BORROWS != _INITIAL_MAX_BORROWS:
        return max(1, int(MAX_BORROWS))
    return _env_int("SMART_LOCKER_MAX_BORROWS", 5, minimum=1)


def default_visible_slots() -> int:
    """Slots always shown on the kiosk cabinet grid.

    Returns:
        ``SMART_LOCKER_MIN_SLOTS`` clamped at 1, or 12.
    """
    return _env_int("SMART_LOCKER_MIN_SLOTS", 12, minimum=1)


def max_locker_slot() -> int:
    """Highest slot number Register Device / change-slot accepts.

    Returns:
        ``SMART_LOCKER_MAX_LOCKER_SLOT`` clamped at 1, or 48.
    """
    return _env_int("SMART_LOCKER_MAX_LOCKER_SLOT", 48, minimum=1)


def session_timeout_seconds() -> int:
    """Idle seconds before a kiosk session ends.

    Returns:
        ``SMART_LOCKER_SESSION_TIMEOUT`` clamped at 1, or 120.
    """
    if SESSION_TIMEOUT_SECONDS != _INITIAL_SESSION_TIMEOUT_SECONDS:
        return max(1, int(SESSION_TIMEOUT_SECONDS))
    return _env_int("SMART_LOCKER_SESSION_TIMEOUT", 120, minimum=1)


def pending_bind_ttl_seconds() -> int:
    """Seconds an armed device-tag bind stays valid.

    Returns:
        ``SMART_LOCKER_PENDING_BIND_TTL`` clamped at 1, or 60.
    """
    if PENDING_BIND_TTL_SECONDS != _INITIAL_PENDING_BIND_TTL_SECONDS:
        return max(1, int(PENDING_BIND_TTL_SECONDS))
    return _env_int("SMART_LOCKER_PENDING_BIND_TTL", 60, minimum=1)

# --- Web server ---
API_HOST = os.getenv("SMART_LOCKER_API_HOST", "0.0.0.0")
API_PORT = _env_int("SMART_LOCKER_API_PORT", 8000)

# --- Source Excel ---
# Catalog spreadsheet on the locker share (SMB/CIFS mount) — on the Pi this
# is the mounted path, e.g. /mnt/locker/device-list.xlsx. Empty disables auto-import.
SOURCE_EXCEL_PATH = os.getenv("SMART_LOCKER_SOURCE_EXCEL_PATH", "")

# Minutes between automatic source imports (startup import + admin Sync still run).
# Minimum 1. Values below 1 are raised to 1 so a zero env cannot spin the importer.
SOURCE_SYNC_INTERVAL_MINUTES = _env_int(
    "SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES", 5, minimum=1
)

# Site overlay: display name and extra Excel header aliases. Storage/API stay
# pm_number. Extra headers are merged with the built-in English lists.
# Comma-separated, case-insensitive. Read on each use so tests can setenv.


def parse_csv_aliases(raw: str | None) -> list[str]:
    """Split a comma-separated header list into stripped lowercase names.

    Args:
        raw: Env value such as ``"Inventory No, Asset Tag"``.

    Returns:
        Lowercased aliases, empty strings dropped.
    """
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


def asset_label() -> str:
    """Kiosk/dashboard noun for the locker join key.

    Returns:
        Label from ``SMART_LOCKER_ASSET_LABEL``, or ``PM number``.
    """
    return (os.getenv("SMART_LOCKER_ASSET_LABEL") or "PM number").strip() or "PM number"


def in_locker_token() -> str:
    """Excel Location cell written when a locker device is not borrowed.

    Returns:
        Token from ``SMART_LOCKER_IN_LOCKER_TOKEN``, or ``Locker``.
    """
    return (os.getenv("SMART_LOCKER_IN_LOCKER_TOKEN") or "Locker").strip() or "Locker"


def calibration_warn_days() -> int:
    """Days before the calibration date that the due-soon badge appears.

    Borrow is refused on the due date itself regardless of this window.
    Read on each call so tests can setenv.

    Returns:
        ``SMART_LOCKER_CALIBRATION_WARN_DAYS`` clamped at 0, or 14.
    """
    return _env_int("SMART_LOCKER_CALIBRATION_WARN_DAYS", 14, minimum=0)



def id_header_extras() -> list[str]:
    """Extra Excel header aliases for the join key.

    Returns:
        Aliases from ``SMART_LOCKER_ID_HEADERS``.
    """
    return parse_csv_aliases(os.getenv("SMART_LOCKER_ID_HEADERS", ""))


def location_header_extras() -> list[str]:
    """Extra Excel header aliases for the Location column.

    Returns:
        Aliases from ``SMART_LOCKER_LOCATION_HEADERS``.
    """
    return parse_csv_aliases(os.getenv("SMART_LOCKER_LOCATION_HEADERS", ""))

# --- Dashboard share launcher ---
# Origin of this Pi as colleagues see it (e.g. http://192.168.1.10:8000).
# Combined with DASHBOARD_SHARE_PATH, startup writes dashboard.url on the locker
# share so a double-click opens the live /dashboard.
PUBLIC_URL = os.getenv("SMART_LOCKER_PUBLIC_URL", "").strip()
DASHBOARD_SHARE_PATH = os.getenv("SMART_LOCKER_DASHBOARD_SHARE_PATH", "").strip()

# --- Photo import ---
# Input folder for device photos — filenames must match the device model
# (e.g., "87V.jpg" applies to all devices with model "87V"). Leave empty to disable.
PHOTO_INPUT_PATH = os.getenv("SMART_LOCKER_PHOTO_INPUT_PATH", "")

# Destination directory inside the frontend static files where photos are served from
PHOTO_SERVE_DIR = BASE_DIR / "smart_locker" / "frontend" / "images"

# --- Security ---
# Environment variable names for the two cryptographic keys (actual keys loaded by key_manager)
ENC_KEY_ENV_VAR = "SMART_LOCKER_ENC_KEY"
HMAC_KEY_ENV_VAR = "SMART_LOCKER_HMAC_KEY"
