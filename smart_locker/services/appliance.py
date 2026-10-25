"""
File: appliance.py
Description: Raspberry Pi appliance actions for the hidden admin panel: stop
             the system (Chromium kiosk, then the smart-locker service), power
             off the board, and discover/extract/merge software update packages.
Project: smart_locker/services
Notes: Stop system SIGTERMs only processes whose command line contains the
       start-kiosk.sh profile marker (smart-locker-kiosk), then runs the
       exact sudoers-whitelisted ``systemctl stop smart-locker`` — an
       explicit stop stays stopped under ``Restart=always``. Shut down runs
       ``sudo -n /usr/bin/systemctl poweroff``. All refuse cleanly on a
       Windows/dev host where the tools are absent.
       Update helpers support Plan 12 single-zip updates (smart_locker_update.zip)
       across USB, CIFS share, and local app directory, plus safe .env key merge.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path, PureWindowsPath

logger = logging.getLogger(__name__)

# Must match ``--user-data-dir=.../smart-locker-kiosk`` in start-kiosk.sh.
KIOSK_PROFILE_MARKER = "smart-locker-kiosk"

# Exact argv the sudoers drop-in allows — no wildcard, no ``systemctl`` from PATH.
_POWEROFF_CMD = ["sudo", "-n", "/usr/bin/systemctl", "poweroff"]
_STOP_SERVICE_CMD = ["sudo", "-n", "/usr/bin/systemctl", "stop", "smart-locker"]
SYSTEMCTL = shutil.which("systemctl")

# Beat between the HTTP response and the self-stop so the reply can flush
# before the listener drops.
_STOP_RESPONSE_DELAY_SECONDS = 0.5

UPDATE_ZIP_NAME = "smart_locker_update.zip"
LEGACY_UPDATE_DIR_NAME = "locker-updates"

MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB

FORBIDDEN_ENV_MERGE_KEYS: frozenset[str] = frozenset(
    {
        "SMART_LOCKER_FAKE_READER",
        "SMART_LOCKER_FAKE_DEFAULT_UID",
    }
)

_SKIP_EXTRACT_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "logs",
        "backups",
        "locker-updates",
        ".update-staging",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
    }
)
_SKIP_EXTRACT_FILES: frozenset[str] = frozenset(
    {
        ".env",
        "last_sync.json",
        "pending_cleared_pms.json",
        UPDATE_ZIP_NAME,
    }
)
_SKIP_EXTRACT_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".key",
    ".pyc",
    ".pyo",
)
_BINARY_DEPLOY_SUFFIXES = (".whl", ".tar.gz", ".deb", ".gz", ".zip")
_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?(SMART_LOCKER_[A-Z0-9_]+)\s*=(.*)$")


class ApplianceUnavailable(Exception):
    """This host cannot perform the requested appliance action (not the Pi)."""


class ApplianceError(Exception):
    """The action was attempted on the Pi but the OS command failed."""


def exit_kiosk() -> None:
    """Stop the Chromium kiosk browser. The FastAPI service stays running.

    Chromium is started by ``deploy/kiosk/start-kiosk.sh`` via XDG autostart.
    Killing it does not restart it until the next graphical login or reboot.

    Raises:
        ApplianceUnavailable: ``pgrep`` is missing or no kiosk process is running.
        ApplianceError: ``pgrep`` failed unexpectedly.
    """
    pgrep = shutil.which("pgrep")
    if pgrep is None:
        raise ApplianceUnavailable(
            "Kiosk exit runs on the Raspberry Pi appliance only."
        )

    try:
        result = subprocess.run(
            [pgrep, "-f", KIOSK_PROFILE_MARKER],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ApplianceError(f"Could not look up kiosk processes: {e}") from e

    # pgrep: 0 = match, 1 = no match, other = error.
    if result.returncode == 1:
        raise ApplianceUnavailable("Kiosk browser is not running.")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"pgrep exit {result.returncode}"
        raise ApplianceError(f"Could not look up kiosk processes: {detail}")

    pids = [int(tok) for tok in result.stdout.split() if tok.isdigit()]
    if not pids:
        raise ApplianceUnavailable("Kiosk browser is not running.")

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError as e:
            raise ApplianceError(f"Could not stop kiosk process {pid}: {e}") from e

    # Hide-cursor helper from start-kiosk.sh; ignore if it was never started.
    pkill = shutil.which("pkill")
    if pkill is not None:
        subprocess.run(
            [pkill, "-x", "unclutter"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    logger.info("Kiosk Chromium stopped (%s pid(s)).", len(pids))


def stop_service() -> None:
    """Stop the ``smart-locker`` service via ``systemctl stop``.

    An explicit ``systemctl stop`` stays stopped — ``Restart=always`` does not
    start it again. The next boot starts the service normally.

    Raises:
        ApplianceUnavailable: systemd is not present (dev/Windows).
        ApplianceError: sudo/systemctl refused or timed out.
    """
    if SYSTEMCTL is None:
        raise ApplianceUnavailable(
            "Stop system runs on the Raspberry Pi appliance only."
        )
    try:
        subprocess.run(
            _STOP_SERVICE_CMD,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or str(e)).strip()
        raise ApplianceError(f"Could not stop the service: {detail}") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ApplianceError(f"Could not stop the service: {e}") from e

    logger.info("smart-locker service stop requested.")


def stop_system() -> None:
    """Close the kiosk browser, then stop the ``smart-locker`` service.

    Runs as a FastAPI background task — the HTTP response is already on the
    wire. The short delay lets the reply flush before the listener drops. A
    browser that is already gone (or cannot be signalled) does not keep the
    service running: the explicit ``systemctl stop`` is the point of the
    button, and ``Restart=always`` must not resurrect the process.
    """
    time.sleep(_STOP_RESPONSE_DELAY_SECONDS)
    try:
        exit_kiosk()
    except (ApplianceUnavailable, ApplianceError) as e:
        logger.warning("Kiosk browser close failed (%s) — stopping the service anyway.", e)
    stop_service()


def shutdown() -> None:
    """Power off the appliance via ``systemctl poweroff``.

    Raises:
        ApplianceUnavailable: systemd is not present (dev/Windows).
        ApplianceError: sudo/systemctl refused or timed out. Typical cause is
            a missing ``/etc/sudoers.d/smart-locker`` poweroff rule — run
            ``sudo bash deploy/install/apply-sudoers.sh`` once.
    """
    if shutil.which("systemctl") is None:
        raise ApplianceUnavailable(
            "Shut down runs on the Raspberry Pi appliance only."
        )

    try:
        subprocess.run(
            _POWEROFF_CMD,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or str(e)).strip()
        raise ApplianceError(f"Could not power off: {detail}") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ApplianceError(f"Could not power off: {e}") from e

    logger.info("Appliance poweroff started.")


def _is_legacy_repo_tree(directory: Path) -> bool:
    """Return True if ``directory`` looks like an unpacked Smart Locker update tree."""
    return (
        directory.is_dir()
        and (directory / "smart_locker" / "app.py").is_file()
        and (directory / "requirements.txt").is_file()
    )


def _find_zip_in_dir(directory: Path) -> Path | None:
    """Return ``smart_locker_update.zip`` inside ``directory`` if present."""
    if not directory.is_dir():
        return None
    direct = directory / UPDATE_ZIP_NAME
    if direct.is_file():
        return direct
    nested = directory / LEGACY_UPDATE_DIR_NAME / UPDATE_ZIP_NAME
    if nested.is_file():
        return nested
    return None


def _find_legacy_tree_in_dir(directory: Path) -> Path | None:
    """Return a valid legacy ``locker-updates`` tree inside ``directory`` if present."""
    if not directory.is_dir():
        return None
    legacy_dir = (
        directory
        if directory.name == LEGACY_UPDATE_DIR_NAME
        else directory / LEGACY_UPDATE_DIR_NAME
    )
    if _is_legacy_repo_tree(legacy_dir):
        return legacy_dir
    if _is_legacy_repo_tree(legacy_dir / "smart_locker"):
        return legacy_dir / "smart_locker"
    return None


def _collect_usb_candidates(
    media_roots: Sequence[Path],
    mnt_roots: Sequence[Path],
) -> list[Path]:
    """Expand ``/media/*/*``, ``/media/*``, and ``/mnt/usb*`` candidate directories."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        if path.is_dir() and path not in seen:
            seen.add(path)
            candidates.append(path)

    for root in media_roots:
        if not root.is_dir():
            continue
        for sub in sorted(root.glob("*/*")):
            _add(sub)
        for sub in sorted(root.glob("*")):
            _add(sub)
        _add(root)

    for mnt in mnt_roots:
        if not mnt.is_dir():
            continue
        for sub in sorted(mnt.glob("usb*")):
            _add(sub)

    return candidates


def _search_candidates(candidates: Sequence[Path]) -> Path | None:
    """Search ``candidates`` for ``smart_locker_update.zip`` first, then legacy trees."""
    for cand in candidates:
        found_zip = _find_zip_in_dir(cand)
        if found_zip is not None:
            return found_zip
    for cand in candidates:
        found_tree = _find_legacy_tree_in_dir(cand)
        if found_tree is not None:
            return found_tree
    return None


def discover_update_package(
    *,
    media_roots: Sequence[Path] | None = None,
    mnt_roots: Sequence[Path] | None = None,
    unmounted_partition_roots: Sequence[Path] | Callable[[], Sequence[Path]] | None = None,
    share_dir: Path | str | None = None,
    source_excel_path: Path | str | None = None,
    app_dir: Path | str | None = None,
) -> Path | None:
    """Locate ``smart_locker_update.zip`` (or legacy ``locker-updates/``) in priority order.

    Priority order:
      1. Mounted USB drives under ``/media/*/*``, ``/media/*``, and ``/mnt/usb*``.
      2. Unmounted USB partitions (``/dev/sd[a-z][0-9]``, probed via ``unmounted_partition_roots``).
      3. Mounted SMB/CIFS shared folder (``/mnt/locker`` and ``dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)``).
      4. Local application directory (``$APP_DIR/smart_locker_update.zip`` or ``$APP_DIR/locker-updates``).

    Args:
        media_roots: Root directories for mounted removable media (default: ``(/media,)``).
        mnt_roots: Root directories searched for ``usb*`` mounts (default: ``(/mnt,)``).
        unmounted_partition_roots: Sequence or callable returning mounted/probed partition roots.
        share_dir: CIFS share directory (default: ``SMART_LOCKER_SHARE_DIR`` or ``/mnt/locker``).
        source_excel_path: Configured ``SMART_LOCKER_SOURCE_EXCEL_PATH`` (default: from env).
        app_dir: Local application root directory.

    Returns:
        Path to ``smart_locker_update.zip`` or legacy ``locker-updates/`` tree, or None.
    """
    resolved_media = (
        [Path(p) for p in media_roots]
        if media_roots is not None
        else [Path("/media")]
    )
    resolved_mnt = (
        [Path(p) for p in mnt_roots]
        if mnt_roots is not None
        else ([Path("/mnt")] if media_roots is None else [])
    )

    # 1. Mounted USB drives
    usb_candidates = _collect_usb_candidates(resolved_media, resolved_mnt)
    usb_found = _search_candidates(usb_candidates)
    if usb_found is not None:
        return usb_found

    # 2. Unmounted USB partitions
    part_roots: Sequence[Path] = ()
    if callable(unmounted_partition_roots):
        part_roots = unmounted_partition_roots()
    elif unmounted_partition_roots is not None:
        part_roots = [Path(p) for p in unmounted_partition_roots]
    part_found = _search_candidates(part_roots)
    if part_found is not None:
        return part_found

    # 3. Mounted SMB/CIFS shared folder
    share_candidates: list[Path] = []
    if share_dir is not None:
        share_candidates.append(Path(share_dir))
    elif media_roots is None:
        env_share = os.environ.get("SMART_LOCKER_SHARE_DIR", "/mnt/locker").strip()
        if env_share:
            share_candidates.append(Path(env_share))

    excel_raw = (
        str(source_excel_path).strip()
        if source_excel_path is not None
        else (os.environ.get("SMART_LOCKER_SOURCE_EXCEL_PATH", "").strip() if media_roots is None else "")
    )
    if excel_raw:
        excel_parent = Path(excel_raw).parent
        if excel_parent not in share_candidates:
            share_candidates.append(excel_parent)

    share_found = _search_candidates(share_candidates)
    if share_found is not None:
        return share_found

    # 4. Local application directory
    if app_dir is not None:
        local_found = _search_candidates([Path(app_dir)])
        if local_found is not None:
            return local_found

    return None


def _validate_zip_member_path(member_name: str, staging_root: Path) -> Path:
    """Validate ``member_name`` against Zip-Slip and return its destination path.

    Args:
        member_name: Raw entry name inside the zip archive.
        staging_root: Resolved staging directory root.

    Returns:
        Resolved target path inside ``staging_root``.

    Raises:
        ValueError: If the entry is absolute, has a drive letter, or escapes ``staging_root``.
    """
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or PureWindowsPath(member_name).drive:
        raise ValueError(f"Unsafe absolute or drive path in update archive: {member_name}")
    parts = [part for part in normalized.split("/") if part and part != "."]
    if not parts or ".." in parts:
        raise ValueError(f"Unsafe relative traversal in update archive: {member_name}")
    target = (staging_root.joinpath(*parts)).resolve()
    try:
        target.relative_to(staging_root)
    except ValueError as exc:
        raise ValueError(f"Zip entry escapes staging directory: {member_name}") from exc
    return target


def _should_skip_extracted_rel(rel_posix: str) -> bool:
    """Return True if a relative archive member path is a runtime/secret file to skip."""
    parts = [part for part in rel_posix.split("/") if part and part != "."]
    if not parts:
        return True
    for part in parts[:-1]:
        if part in _SKIP_EXTRACT_DIRS:
            return True
    fname = parts[-1]
    if fname in _SKIP_EXTRACT_FILES or fname in _SKIP_EXTRACT_DIRS:
        return True
    if fname.startswith(".env.") and fname != ".env.example":
        return True
    lower = fname.lower()
    if any(lower.endswith(suffix) for suffix in _SKIP_EXTRACT_SUFFIXES):
        return True
    if rel_posix.startswith("smart_locker/frontend/images/") or "/smart_locker/frontend/images/" in f"/{rel_posix}":
        return True
    return False


def _should_normalize_extracted_lf(rel_posix: str) -> bool:
    """Return True if an extracted file should have CRLF converted to LF."""
    lower = rel_posix.lower()
    if any(lower.endswith(ext) for ext in _BINARY_DEPLOY_SUFFIXES):
        return False
    if rel_posix in {".env.example", "VERSION", ".python-version"} or lower.endswith("/.env.example"):
        return True
    if rel_posix.startswith("deploy/") or "/deploy/" in f"/{rel_posix}":
        return True
    return lower.endswith(
        (".sh", ".service", ".desktop", ".conf", ".rules", ".snippet", ".example")
    )


def _unwrap_single_root_if_needed(staging_root: Path) -> Path:
    """Flatten a single top-level wrapper folder into ``staging_root`` if needed."""
    if (staging_root / "smart_locker" / "app.py").is_file():
        return staging_root
    children = [p for p in staging_root.iterdir() if p.is_dir()]
    files = [p for p in staging_root.iterdir() if p.is_file()]
    if len(children) == 1 and not files:
        wrapper = children[0]
        if (wrapper / "smart_locker" / "app.py").is_file():
            for item in list(wrapper.iterdir()):
                shutil.move(str(item), str(staging_root / item.name))
            wrapper.rmdir()
    return staging_root


def extract_update_zip(zip_path: Path, staging_dir: Path) -> Path:
    """Safely extract ``smart_locker_update.zip`` into ``staging_dir``.

    Enforces Zip-Slip path containment, rejects symlink entries, skips runtime
    secrets/databases/device photos if present, normalizes LF line endings on
    ``deploy/`` scripts and ``.env.example``, and validates that the extracted
    tree contains ``smart_locker/app.py`` and ``requirements.txt``.

    Args:
        zip_path: Path to the ``.zip`` update archive.
        staging_dir: Clean destination directory for extraction.

    Returns:
        Resolved path to the validated staging root directory.

    Raises:
        FileNotFoundError: If ``zip_path`` does not exist.
        ValueError: If the archive is corrupt, contains unsafe paths/symlinks,
            or is missing required application files.
    """
    if not zip_path.is_file():
        raise FileNotFoundError(f"Update archive not found: {zip_path}")

    staging_root = staging_dir.expanduser().resolve()
    staging_root.mkdir(parents=True, exist_ok=True)

    try:
        zf_ctx = zipfile.ZipFile(zip_path, mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupt update zip archive: {zip_path}") from exc

    with zf_ctx as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(
                f"Update archive has too many entries ({len(infos)} > {MAX_ZIP_ENTRIES})"
            )
        declared_total = sum(max(0, info.file_size) for info in infos)
        if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError(
                f"Update archive uncompressed size ({declared_total} bytes) exceeds limit "
                f"({MAX_ZIP_UNCOMPRESSED_BYTES} bytes)"
            )

        extracted_total = 0
        for info in infos:
            raw_name = info.filename
            if not raw_name or raw_name.endswith("/") or raw_name.endswith("\\"):
                _validate_zip_member_path(raw_name.rstrip("/\\") or "dir", staging_root)
                continue

            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError(f"Symlink entries are forbidden in update archive: {raw_name}")

            target = _validate_zip_member_path(raw_name, staging_root)
            rel_posix = target.relative_to(staging_root).as_posix()
            if _should_skip_extracted_rel(rel_posix):
                continue

            with zf.open(info, "r") as member_fp:
                data = member_fp.read(MAX_ZIP_UNCOMPRESSED_BYTES - extracted_total + 1)
            extracted_total += len(data)
            if extracted_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"Update archive uncompressed data exceeds limit "
                    f"({MAX_ZIP_UNCOMPRESSED_BYTES} bytes)"
                )

            if _should_normalize_extracted_lf(rel_posix):
                data = data.replace(b"\r\n", b"\n")

            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if rel_posix.endswith(".sh"):
                target.chmod(0o755)

    _unwrap_single_root_if_needed(staging_root)

    if not (staging_root / "smart_locker" / "app.py").is_file() or not (
        staging_root / "requirements.txt"
    ).is_file():
        raise ValueError(
            "Invalid update archive: missing smart_locker/app.py or requirements.txt"
        )

    return staging_root


def merge_env_defaults(env_path: Path, example_path: Path) -> list[str]:
    """Append missing ``SMART_LOCKER_*`` keys from ``example_path`` into ``env_path``.

    Never overwrites or modifies existing keys, values, or comments in ``env_path``.
    Skips development-only keys in ``FORBIDDEN_ENV_MERGE_KEYS``
    (``SMART_LOCKER_FAKE_READER``, ``SMART_LOCKER_FAKE_DEFAULT_UID``).

    Args:
        env_path: Path to the live ``.env`` file.
        example_path: Path to ``.env.example``.

    Returns:
        List of ``SMART_LOCKER_*`` key names appended to ``env_path``.
    """
    if not example_path.is_file():
        return []

    example_text = example_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    existing_keys: set[str] = set()
    existing_bytes = b""

    if env_path.is_file():
        existing_bytes = env_path.read_bytes()
        existing_text = existing_bytes.decode("utf-8", errors="replace")
        for line in existing_text.splitlines():
            match = _ENV_KEY_RE.match(line)
            if match:
                existing_keys.add(match.group(1))

    added_keys: list[str] = []
    lines_to_append: list[str] = []
    seen_example_keys: set[str] = set()

    for raw_line in example_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_KEY_RE.match(raw_line)
        if not match:
            continue
        key, val = match.group(1), match.group(2)
        if key in FORBIDDEN_ENV_MERGE_KEYS or key in seen_example_keys:
            continue
        seen_example_keys.add(key)
        if key not in existing_keys:
            added_keys.append(key)
            lines_to_append.append(f"{key}={val}")

    if not lines_to_append:
        return []

    prefix = b""
    if existing_bytes and not existing_bytes.endswith(b"\n"):
        prefix = b"\n"
    payload = prefix + ("\n".join(lines_to_append) + "\n").encode("utf-8")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    with env_path.open("ab") as fh:
        fh.write(payload)

    return added_keys
