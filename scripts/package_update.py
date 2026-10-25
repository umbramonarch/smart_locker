"""
File: package_update.py
Description: Build a single smart_locker_update.zip archive on a laptop/PC and
             optionally copy it directly to a USB stick or shared folder for
             one-click Raspberry Pi Software Update.
Project: smart_locker/scripts
Notes: Usage:
         python -m scripts.package_update
         python -m scripts.package_update --dest E:\\
         python -m scripts.package_update --with-deps --dest E:\\
       Always writes <repo>/smart_locker_update.zip (unless --output overrides
       it). Excludes runtime secrets (.env, *.db*, logs/, backups/, venv/,
       smart_locker/frontend/images/*) and normalizes deploy/ scripts and unit
       files to Unix LF line endings even when built on Windows.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
UPDATE_ZIP_NAME = "smart_locker_update.zip"

PAYLOAD_DIRS = ("smart_locker", "config", "scripts", "deploy")
PAYLOAD_FILES = (
    "requirements.txt",
    ".env.example",
    "VERSION",
    ".python-version",
    "GUIDE.md",
    "PROJECT-NOTES.md",
    "README.md",
    "CHANGELOG.md",
)

SKIP_DIR_NAMES = frozenset(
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
SKIP_FILE_NAMES = frozenset(
    {
        ".env",
        "last_sync.json",
        "pending_cleared_pms.json",
        UPDATE_ZIP_NAME,
    }
)
SKIP_FILE_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".key",
    ".pyc",
    ".pyo",
    ".zip.tmp",
)
BINARY_DEPLOY_SUFFIXES = (".whl", ".tar.gz", ".deb", ".gz", ".zip")


def compute_version(repo: Path) -> str:
    """Compute a version string from VERSION, git describe, or requirements mtime.

    Args:
        repo: Repository root directory.

    Returns:
        Non-empty version string.
    """
    existing = repo / "VERSION"
    if existing.is_file():
        version = existing.read_text(encoding="utf-8").strip()
        if version:
            return version

    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            raw = result.stdout.strip().replace("/", "-")
            normalized = "-".join(raw.split())
            if normalized:
                return normalized
    except FileNotFoundError:
        pass

    reqs = repo / "requirements.txt"
    stamp = int(reqs.stat().st_mtime) if reqs.is_file() else 0
    return f"mtime-{stamp}"


def _is_excluded_rel_path(rel_posix: str, *, with_deps: bool) -> bool:
    """Return True if a repository-relative POSIX path must be excluded.

    Args:
        rel_posix: Forward-slash path relative to the repository root.
        with_deps: Whether offline wheelhouse/system-packages are included.

    Returns:
        True when the path must not be written into the update archive.
    """
    parts = [part for part in rel_posix.split("/") if part]
    if not parts:
        return True

    for part in parts[:-1]:
        if part in SKIP_DIR_NAMES:
            return True

    filename = parts[-1]
    if filename in SKIP_FILE_NAMES or filename in SKIP_DIR_NAMES:
        return True
    if filename.startswith(".env.") and filename != ".env.example":
        return True
    lower_name = filename.lower()
    if any(lower_name.endswith(suffix) for suffix in SKIP_FILE_SUFFIXES):
        return True

    if rel_posix.startswith("smart_locker/frontend/images/"):
        return True

    if not with_deps:
        if rel_posix.startswith("deploy/wheelhouse/") and lower_name.endswith(
            (".whl", ".tar.gz")
        ):
            return True
        if rel_posix.startswith("deploy/system-packages/") and lower_name.endswith(".deb"):
            return True

    return False


def _should_normalize_lf(rel_posix: str) -> bool:
    """Return True if the archive member should have CRLF normalized to LF.

    Args:
        rel_posix: Forward-slash path relative to the repository root.

    Returns:
        True when ``\\r\\n`` bytes should be converted to ``\\n``.
    """
    if rel_posix in {".env.example", "VERSION", ".python-version"}:
        return True
    lower = rel_posix.lower()
    if any(lower.endswith(ext) for ext in BINARY_DEPLOY_SUFFIXES):
        return False
    if rel_posix.startswith("deploy/"):
        return True
    return lower.endswith(
        (".sh", ".service", ".desktop", ".conf", ".rules", ".snippet", ".example")
    )


def _zip_info_for_file(src: Path, arcname: str) -> zipfile.ZipInfo:
    """Construct a ZipInfo with POSIX permissions preserved for ``arcname``.

    Args:
        src: Source file on disk.
        arcname: Forward-slash archive member name.

    Returns:
        Configured :class:`zipfile.ZipInfo`.
    """
    st = src.stat()
    dt = time.localtime(st.st_mtime)[:6]
    info = zipfile.ZipInfo(filename=arcname, date_time=dt)
    info.compress_type = zipfile.ZIP_DEFLATED
    mode = 0o755 if arcname.endswith(".sh") else 0o644
    info.external_attr = (0o100000 | mode) << 16
    return info


def _write_member(zf: zipfile.ZipFile, src: Path, rel_posix: str) -> None:
    """Write ``src`` into ``zf`` as ``rel_posix`` with LF normalization if needed.

    Args:
        zf: Open zip archive for writing.
        src: Source file path on disk.
        rel_posix: Forward-slash path inside the zip.
    """
    raw = src.read_bytes()
    if _should_normalize_lf(rel_posix):
        raw = raw.replace(b"\r\n", b"\n")
    info = _zip_info_for_file(src, rel_posix)
    zf.writestr(info, raw)


def build_update_zip(
    repo: Path,
    zip_path: Path | None = None,
    *,
    with_deps: bool = False,
) -> Path:
    """Package the repository into a clean ``smart_locker_update.zip`` archive.

    Args:
        repo: Repository root directory.
        zip_path: Destination ``.zip`` path (default: ``<repo>/smart_locker_update.zip``).
        with_deps: Include ``deploy/wheelhouse/*.whl`` and ``deploy/system-packages/*.deb``
            when True; omit them by default for fast code updates.

    Returns:
        Resolved path to the written ``.zip`` file.

    Raises:
        FileNotFoundError: If ``repo`` does not look like a Smart Locker repository.
    """
    repo = repo.expanduser().resolve()
    if not (repo / "smart_locker" / "app.py").is_file():
        raise FileNotFoundError(f"Not a smart_locker repo: {repo}")

    target_zip = (
        zip_path.expanduser().resolve()
        if zip_path is not None
        else (repo / UPDATE_ZIP_NAME).resolve()
    )
    target_zip.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=".smart_locker_update.",
        suffix=".zip.tmp",
        dir=str(target_zip.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            written: set[str] = set()

            for dir_name in PAYLOAD_DIRS:
                src_dir = repo / dir_name
                if not src_dir.is_dir():
                    continue
                for root, dirnames, filenames in os.walk(src_dir):
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if d not in SKIP_DIR_NAMES and not (Path(root) / d).is_symlink()
                    )
                    for fname in sorted(filenames):
                        fpath = Path(root) / fname
                        if fpath.is_symlink() or not fpath.is_file():
                            continue
                        if fpath.resolve() == target_zip or fpath.resolve() == tmp_path:
                            continue
                        rel_posix = fpath.relative_to(repo).as_posix()
                        if _is_excluded_rel_path(rel_posix, with_deps=with_deps):
                            continue
                        _write_member(zf, fpath, rel_posix)
                        written.add(rel_posix)

            for file_name in PAYLOAD_FILES:
                if file_name == "VERSION":
                    continue
                src_file = repo / file_name
                if not src_file.is_file() or src_file.is_symlink():
                    continue
                if _is_excluded_rel_path(file_name, with_deps=with_deps):
                    continue
                _write_member(zf, src_file, file_name)
                written.add(file_name)

            version_str = compute_version(repo)
            version_info = zipfile.ZipInfo(
                filename="VERSION",
                date_time=time.localtime()[:6],
            )
            version_info.compress_type = zipfile.ZIP_DEFLATED
            version_info.external_attr = (0o100000 | 0o644) << 16
            zf.writestr(version_info, (version_str + "\n").encode("utf-8"))
            written.add("VERSION")

        os.replace(tmp_path, target_zip)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return target_zip


def list_removable_drives() -> list[Path]:
    """Return Windows removable drive roots (empty on other platforms).

    Returns:
        Paths such as ``D:\\``.
    """
    if sys.platform != "win32":
        return []
    import ctypes

    drives: list[Path] = []
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    for index in range(26):
        if not bitmask & (1 << index):
            continue
        letter = f"{chr(ord('A') + index)}:\\"
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(letter)
        if drive_type == 2:
            drives.append(Path(letter))
    return drives


def resolve_update_dest(
    dest_arg: str | None, *, drives: list[Path] | None = None
) -> Path | None:
    """Resolve the destination ``.zip`` path on a USB stick or folder.

    Args:
        dest_arg: ``--dest`` CLI value, or None to auto-detect a single removable drive.
        drives: Optional pre-discovered removable drive list (defaults to
            ``list_removable_drives()``).

    Returns:
        Destination ``.zip`` path, or None if no external copy was requested/found.

    Raises:
        SystemExit: If multiple removable drives exist and ``--dest`` was omitted.
    """
    if dest_arg:
        dest = Path(dest_arg).expanduser()
        if dest.suffix.lower() == ".zip":
            return dest
        return dest / UPDATE_ZIP_NAME

    detected = list_removable_drives() if drives is None else drives
    if len(detected) == 1:
        return detected[0] / UPDATE_ZIP_NAME
    if len(detected) > 1:
        letters = ", ".join(str(path) for path in detected)
        print(
            f"Several removable drives: {letters}. Pass --dest D:\\",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return None


def main(argv: list[str] | None = None) -> int:
    """Build ``smart_locker_update.zip`` and optionally copy it to ``--dest``.

    Args:
        argv: CLI arguments without the program name.

    Returns:
        Process exit code (0 on success).
    """
    parser = argparse.ArgumentParser(
        description=(
            "Build smart_locker_update.zip and optionally copy it to a USB drive or shared folder."
        )
    )
    parser.add_argument(
        "--dest",
        help="USB drive, shared folder, or .zip file path to copy smart_locker_update.zip to.",
    )
    parser.add_argument(
        "--repo",
        default=str(REPO_ROOT),
        help="Repository root (default: this checkout).",
    )
    parser.add_argument(
        "--output",
        help="Output .zip path (default: <repo>/smart_locker_update.zip).",
    )
    parser.add_argument(
        "--with-deps",
        action="store_true",
        help="Include deploy/wheelhouse/*.whl and deploy/system-packages/*.deb in the archive.",
    )
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    output_path = Path(args.output).expanduser().resolve() if args.output else None

    built_zip = build_update_zip(repo, output_path, with_deps=args.with_deps)
    print(f"Wrote {built_zip}")

    dest = resolve_update_dest(args.dest)
    if dest is not None:
        dest_resolved = dest.resolve()
        if dest_resolved != built_zip.resolve():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(built_zip, dest)
        print(f"Wrote {dest}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
