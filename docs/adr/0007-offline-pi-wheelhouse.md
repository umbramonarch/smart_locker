# ADR 0007: Offline Pi wheelhouse and `smart_locker_update.zip` update pipeline

**Architecture Decision Record** — a short note for a choice that is expensive to undo (protocol, pinout, crate vs vendor HAL, flash layout). **Not** a Rust-only file. Most work never needs one; put tiny decisions in the git Issue.

Copy to `docs/adr/NNNN-title.md` in the **project**. Number from `0001`.

Date: 2026-08-28 (amended 2026-10-25 for Plan 12 single-zip update pipeline)
Status: accepted

## Context

Production is Raspberry Pi OS trixie: **Python 3.13 / cp313**. The appliance has no internet access at runtime; it connects only to local USB media and the internal SMB/CIFS locker file share (`/mnt/locker`). `pyscard` has no aarch64 PyPI wheel; it comes from `.deb`s. Field updates must work offline without `git pull` on the appliance.

Dev/Windows is Python **3.11+**. CI runs 3.11 and 3.13. Do not treat 3.12 as the product pin.

## Options

1. `apt` / PyPI at install time on the Pi.
2. Offline wheelhouse built for cp313 + system `.deb`s for provisioning (`install.sh`), paired with a single-archive update builder (`python -m scripts.package_update` -> `smart_locker_update.zip`, with `scripts.copy_update` kept as a compatible alias) applied by `deploy/install/update.sh` from USB or the `/mnt/locker` CIFS share.
3. Docker image pulled at site.

## Decision

We pick **option 2** because the site is air-gapped from the internet:

- **Initial provisioning (`install.sh`):** installs offline wheels from `deploy/wheelhouse/*.whl` and OS `.deb`s from `deploy/system-packages/*.deb`. Keep `requirements.txt` (no `pyproject.toml` for this product).
- **In-field updates (`package_update.py` + `update.sh`, Plan 12):**
  - On a laptop/PC, `python -m scripts.package_update` (or `python -m scripts.copy_update`) builds `smart_locker_update.zip` containing `smart_locker/`, `config/`, `scripts/`, `deploy/`, `requirements.txt`, `.env.example`, `VERSION`, and docs, with `deploy/` scripts normalized to Unix `LF` line endings and runtime/secret paths (`.env`, `*.db*`, `logs/`, `backups/`, `venv/`, `smart_locker/frontend/images/*`) strictly excluded. By default, wheelhouse `.whl` and `.deb` files are omitted for fast code updates; `--with-deps` includes them when dependencies change.
  - On the Pi, `deploy/install/update.sh` searches for `smart_locker_update.zip` (or a legacy `locker-updates/` tree) in strict priority order:
    1. Mounted USB drives (`/media/*/*`, `/media/*`, `/mnt/usb*`)
    2. Unmounted USB partitions (`/dev/sd[a-z][0-9]`, mounted read-only onto a temporary directory, copied to `$APP_DIR/smart_locker_update.zip`, and immediately unmounted)
    3. The mounted SMB/CIFS locker share (`/mnt/locker/smart_locker_update.zip` or `dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)`)
    4. Local `$APP_DIR/smart_locker_update.zip` (or `$APP_DIR/locker-updates`)
  - `update.sh` extracts the archive into `$STAGING_DIR` (enforcing Zip-Slip traversal checks, symlink rejection, and entry/byte ceilings), refuses same-version (`up_to_date`) or older-version (`failed`) packages before stopping the service, snapshots code + SQLite DB, syncs updated code while preserving runtime files (`.env`, `smart_locker.db*`, `last_sync.json`, `pending_cleared_pms.json`, `logs/`, `backups/`, `venv/`, `deploy/wheelhouse/`, `deploy/system-packages/`, `smart_locker/frontend/images/`), appends any newly introduced `SMART_LOCKER_*` keys from `.env.example` into `.env` without overwriting existing settings (and never merging `SMART_LOCKER_FAKE_READER` or `SMART_LOCKER_FAKE_DEFAULT_UID`), runs `scripts.migrate_db` as `$APP_USER`, restarts `smart-locker.service`, verifies `/api/health`, and auto-rolls back on failure.
- **Trust boundary for CIFS share updates:** `smart_locker_update.zip` is an unsigned archive and `update.sh` runs as `root` (including `deploy/install/apply-sudoers.sh`) when an admin triggers **Software Update** on the kiosk. Because `find_share_source` (`deploy/install/update.sh`) and `discover_update_package` (`smart_locker/services/appliance.py`) search both `SHARE_DIR` (`/mnt/locker`) and `dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)`, **write access to both `SHARE_DIR` (`/mnt/locker`) and the directory holding `SMART_LOCKER_SOURCE_EXCEL_PATH` is inside the appliance code-execution trust boundary**: any account or workstation permitted by the share ACL to write `smart_locker_update.zip` (or `locker-updates/`) into either directory can stage an update package that a kiosk admin can apply as root when no USB update is plugged in. Share write permissions on both locations must therefore be restricted to trusted operators/admins.

## Consequences

- Good: one-command laptop zip build (`smart_locker_update.zip`) works across Windows/macOS/Linux with guaranteed `LF` scripts; updates can be delivered via USB stick or the internal `/mnt/locker` share without internet; same/older versions are refused before stopping the service; bad updates auto-roll back code + DB.
- Cost / follow-up: share write ACLs on both `/mnt/locker` (`SHARE_DIR`) and the `SMART_LOCKER_SOURCE_EXCEL_PATH` folder govern who can stage an update package over the network; `logs/update-status.json` records `source` so operators can see which path was applied. Rebuild the wheelhouse and pass `--with-deps` when `requirements.txt` or the Pi Python ABI changes. Do not enable `SMART_LOCKER_FAKE_READER` in production.
- Hardware / recovery if this is firmware: re-run `install.sh` from USB + restore `backups/`; do not flash random OS images over the SD without a backup.
