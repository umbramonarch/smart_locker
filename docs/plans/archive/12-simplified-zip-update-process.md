# Plan 12: Simplified Zip Update Process (Laptop Zip Builder + USB / Shared Folder Update)

**Target:** `scripts/package_update.py` (and `scripts/copy_update.py`), `deploy/install/update.sh`, `smart_locker/services/appliance.py`, `tests/`  
**Goal:** Replace the fragile multi-file manifest/wheelhouse update pipeline with a simple two-part workflow:
1. Run one command on your laptop to create `smart_locker_update.zip` (and optionally copy it straight to a USB drive or the shared folder).
2. On the Pi, click **Software Update** in Admin—it finds `smart_locker_update.zip` on the USB stick or `/mnt/locker` shared folder, unpacks it, runs `python -m scripts.migrate_db`, safely adds any new keys from `.env.example` into `.env`, and restarts `smart-locker.service`.

---

## 1. Root Cause in Current Codebase

1. **Overly Complex Packaging (`scripts/copy_update.py`):**
   - Currently builds a multi-folder directory (`locker-updates/`) with a strict SHA-256 `MANIFEST.sha256` over every file and requires `deploy/wheelhouse/*.whl` and `deploy/system-packages/*.deb` to be present unless `--code-only` is passed.
2. **Fragile 596-Line Bash Script (`deploy/install/update.sh`):**
   - Performs complex `MANIFEST.sha256` verification, `tar` archive creation/rollback, wheelhouse `pip install --dry-run` checks, and multi-stage JSON status writes that fail whenever a single file hash or wheelhouse check mismatches.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Laptop Step — Create `scripts/package_update.py` (Single `.zip` Builder)
1. Create `scripts/package_update.py` (and keep `python -m scripts.copy_update` as a compatible alias):
   - **Usage on your laptop:**
     ```powershell
     # Build smart_locker_update.zip in the project root (or copy directly to USB / shared folder):
     python -m scripts.package_update
     python -m scripts.package_update --dest E:\
     ```
   - **What it packages into `smart_locker_update.zip`:**
     - `smart_locker/` (all Python backend + frontend HTML/CSS/JS)
     - `config/`
     - `scripts/`
     - `deploy/` (including `wheelhouse/` only if `--with-deps` is requested; default is fast, lightweight code + scripts + config)
     - `requirements.txt`, `.env.example`, `GUIDE.md`, `README.md`, `CHANGELOG.md`
   - **What it strictly excludes:**
     - `.env`, `*.db`, `*.db-wal`, `*.db-shm`, `logs/`, `backups/`, `venv/`, `.git/`, `__pycache__/`, `.pytest_cache/`, `smart_locker/frontend/images/*` (user device photos).
   - Ensures all `deploy/**/*.sh` scripts inside the zip are written with Unix `LF` line endings even when built on Windows.

### Step 2.2: Pi Step — Streamline `deploy/install/update.sh` & `smart_locker/services/appliance.py`
1. **Discovery (`smart_locker/services/appliance.py` & `deploy/install/update.sh`):**
   - Search for `smart_locker_update.zip` (or legacy `locker-updates/` folder for backward compatibility) in this order:
     1. Mounted USB drives under `/media/*/*` and `/mnt/usb*`
     2. Unmounted USB partitions (`/dev/sd[a-z][0-9]`, auto-mounted read-only)
     3. The mounted SMB/CIFS shared folder (`/mnt/locker/smart_locker_update.zip` or the directory containing `SMART_LOCKER_SOURCE_EXCEL_PATH`)
2. **Execution Steps in `deploy/install/update.sh`:**
   - **Step 1 (Extract & Sync Code):**
     - Unzip `smart_locker_update.zip` into a clean temporary staging directory (`mktemp -d`).
     - Copy updated application files (`smart_locker/`, `config/`, `scripts/`, `deploy/`, `requirements.txt`, `.env.example`) into `$APP_DIR`, preserving `.env`, `smart_locker.db`, `logs/`, and `smart_locker/frontend/images/`.
     - Normalize `LF` line endings and `chmod +x` on `deploy/install/*.sh` and `deploy/kiosk/start-kiosk.sh`.
   - **Step 2 (Safe `.env` Merge):**
     - Never overwrite `.env`.
     - Compare keys in `.env.example` against `$APP_DIR/.env`; if any new `SMART_LOCKER_*` key was introduced in `.env.example` and is missing from `.env`, append it with its default value.
   - **Step 3 (Database Migration — `scripts.migrate_db`):**
     - Run `sudo -u "$APP_USER" "$VENV_DIR/bin/python" -m scripts.migrate_db` against the local `smart_locker.db` so any new columns or schema changes are applied automatically before the service restarts.
   - **Step 4 (Restart Service):**
     - Fix ownership permissions (`chown` runtime files to `$APP_USER:$APP_GROUP`), write `"state": "succeeded"` to `logs/update-status.json`, and run `systemctl restart smart-locker.service`.

---

## 3. Verification & Tests

1. **Packaging Script Tests (`tests/test_package_update.py`):**
   - Run `package_update` into a `tmp_path` zip file.
   - Verify `smart_locker_update.zip` is created, contains `smart_locker/app.py`, `scripts/migrate_db.py`, and `.env.example`, Never contains `.env` or `*.db`, and all `.sh` files inside the zip have `LF` line endings (`\r\n` absent).
2. **Migration & `.env` Merge Tests:**
   - Verify running the `.env` merge helper adds missing keys from `.env.example` while leaving existing `SMART_LOCKER_ENC_KEY`, `SMART_LOCKER_HMAC_KEY`, and custom settings untouched.
   - Verify `scripts/migrate_db.py` is idempotent when run repeatedly during updates.
