# PROJECT-NOTES.md

## Project

- **Name:** smart_locker
- **Purpose (one sentence):** Offline Raspberry Pi kiosk: tap an NFC work card, then borrow or return equipment (NFC sticker on the same reader, or pick on screen); SQLite on the Pi, Excel on the locker file share.
- **Kind:** mixed — FastAPI service + vanilla kiosk UI + Raspberry Pi appliance (`deploy/`)

## Stack

- **Languages:** Python (backend, scripts, tests) + vanilla HTML/CSS/JS (kiosk and `/dashboard`)
- **Language pack(s) to follow:** python (TypeScript-React is not used)
- **Conventions:** Google docstrings, existing layout (`smart_locker/` package at repo root, `requirements.txt` not `pyproject.toml`)
- **Important versions:** Python 3.11+ on Windows/dev (floor); **Python 3.13 / cp313** on Raspberry Pi OS trixie (production pin, also `.python-version`). pytest 8. No Node runtime for the product.

## How to build / test / flash

```text
python -m venv venv
.\venv\Scripts\Activate
pip install -r requirements.txt -r requirements-dev.txt
python -m scripts.bootstrap_dev      # single-command dev bootstrap (.env, keys, DB, sample devices & fake NFC cards)
# or manual: python -m scripts.generate_key -> .env -> python -m scripts.init_db -> python -m scripts.enroll_card
python -m smart_locker.app           # kiosk API + UI on :8000

python -m pytest tests/ -v           # ~371 items, no NFC hardware

# Pi (offline): copy tree + wheelhouse + .debs, then
sudo bash deploy/install/install.sh
# then .env from deploy/.env.pi.example, init_db, enroll admin, mount the locker share, start service
```

- **CI:** CI `.github/workflows/ci.yml` on pull requests and on push to `main`. Matrix Python 3.11 and 3.13: `pip install -r requirements.txt -r requirements-dev.txt`, `ruff check .`, `mypy --config-file mypy.ini smart_locker config scripts`, and `python -m pytest tests/ -v --durations=10 --cov=smart_locker --cov-report=term-missing --cov-fail-under=80`. OpenAPI schema exported via `python -m scripts.export_openapi` to `docs/openapi.json`. No `pip install -e .`. Pytest on the work branch remains the merge gate.
- **Manual verification:** real ACR1252U work-card tap, then device-sticker borrow/return, Riverdi touch screen, CIFS import/export. Checklist: `deploy/PI-VALIDATION-CHECKLIST.md`.

## Hardware risk

- **Applies?** yes — production is a Raspberry Pi 4 + ACR1252U USB NFC reader + Riverdi 10.1" HDMI/USB touch panel (panel has its own 7–14 V PSU). Official Pi 4 5 V / 3 A PSU; phone chargers under-voltage the board.
- **If yes:** do not flash random OS images over the appliance SD without a backup. Do not put the SQLite database on the CIFS mount. Do not enable `SMART_LOCKER_FAKE_READER` on the Pi. Recovery: `update.sh` auto-rollback, or re-run `install.sh` from USB + restore `backups/`. Never guess GPIO/pin numbers — this product is USB + HDMI, not a HAT.

## Do

- Follow the personal engineering playbook (work type → checklist). Full method: `D:\projects\guide` — start at `00-start-here.md`.
- Write tests from the stated acceptance / bug / current behavior only.
- Keep diffs on-Issue. New dependencies need an explicit why, pin, and license.
- Work on a short-lived branch from `main` (`feature/`, `fix/`, `refactor/`, `docs/`, `chore/`, `hotfix/`, `spike/`). MR into `main`. Delete the branch after merge.
- Keep `deploy/*.sh`, `*.service`, `*.desktop` LF (`.gitattributes`). Run Pi scripts as `sudo bash …`.
- Log card events as "Card inserted on \<reader\>" and sticker taps as "Device tag on \<reader\>" — never a raw UID.

## Don't

- Don't invent requirements, extra features, or extra files.
- Don't commit to `main` or create `develop`.
- Don't guess pin numbers, voltages, clocks, or fuse/lock bits.
- Don't add frameworks or services not in this file.
- Don't put SQLite on the CIFS share (WAL is unreliable there).
- Don't “fix” CIFS file-watchers with watchdog `PollingObserver`.
- Don't enable the fake NFC reader in production.
- Don't `source` `.env` from root scripts (`update.sh` parses KEY=VALUE on purpose).
- Don't run uvicorn with multiple workers (in-memory session + SSE + NFC).
- Don't reorganize `smart_locker/` into plugins until that work is an explicit session.

## Repo-specific

- **Secrets:** `.env` (gitignored). Two keys: `SMART_LOCKER_ENC_KEY` (AES-256-GCM), `SMART_LOCKER_HMAC_KEY` (HMAC-SHA256 card lookup).
- **Locker share (Pi: `/mnt/locker`):** The source Excel workbook and photos live at the share root (`deploy/.env.pi.example`). Share down ≠ kiosk down. `smart_locker_update.zip` can also be placed on `/mnt/locker` (or a USB stick) for **Software Update**.
- **Excel import:** `smart_locker/sync/source_import.py` — catalog refresh for PMs already in SQLite (never inserts locker rows). English headers and aliases (case-insensitive); extra aliases via `SMART_LOCKER_ID_HEADERS` / `SMART_LOCKER_LOCATION_HEADERS`. Re-import never overwrites `locker_slot` / `image_path` / `description` / `tag_hmac` / `status` / `current_borrower_id`. Catalog fields (name, type, serial, manufacturer, model, calibration) still update. Person names in Location replace the self-register list (names that leave Excel are removed). `devices.barcode` is unused leftover (not imported). A Slot column is unused. Scheduler: startup + every 5 minutes (`SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES`) + admin Sync; last-sync persisted next to the DB. Local files use a watcher; CIFS is polled because inotify cannot see remote writes.
- **Excel write-back:** `smart_locker/sync/location_writeback.py` — SQLite is the source of truth for locker devices; after borrow/return, Register Device, device deletion (`DELETE`/`POST .../delete` on `/api/admin/devices/{id}` and `/api/dashboard/devices/{id}`, clearing `Location` to `""` when available or keeping the borrower's display name when deleted while borrowed, with pending retries persisted next to `last_sync.json`), locker owner edits (`POST /api/dashboard/owner` and `POST /api/admin/devices/{id}/owner`), and each source import, the Pi writes **only** the Location column by PM. Available → `SMART_LOCKER_IN_LOCKER_TOKEN` (default `Locker`); borrowed → borrower name. Other columns/sheets stay. Locked or missing workbook: log + retry, never crash the kiosk. Do not edit Location directly in the Excel file for locker devices (the Pi overwrites that cell from SQLite); edit locker owners from the dashboard (**Inventory**, **Locker**, or 5-tap Admin) or kiosk Admin **Register Device**, which update SQLite first (auto-creating a cardless "Pending Card" user row when needed) and mirror Location to Excel. Non-locker PM edits on the dashboard write directly to Excel.
- **Asset label:** `SMART_LOCKER_ASSET_LABEL` (default `PM number`) is the kiosk/dashboard noun. Storage and JSON stay `pm_number`. Public `GET /api/config` returns `{ "asset_label": ... }`.
- **NFC device tags:** same ACR1252U as work cards. Store `devices.tag_hmac` only (same HMAC key as `users.uid_hmac`). Kiosk `GET /api/devices` and dashboard Locker JSON may expose `has_tag: bool`, never the digest; Excel export is Tagged Yes/No. Logged-in tap of a **borrowed** sticker returns it under the two-step Return → Borrow flow (the original borrower is credited and `performed_by` records the tapping user; the next tap borrows it under the logged-in user — no one-step handover prompt); idle tap of a **borrowed** sticker returns it without a work card (slot overlay); available tags do not borrow from idle.
- **Calibration:** `devices.calibration_due` warns on due today or overdue loans without blocking borrow or transfer; return always works. `SMART_LOCKER_CALIBRATION_WARN_DAYS` (default 14) sets the due-soon badge window on kiosk cards and dashboard cells; `GET /api/devices`, `/api/dashboard/devices`, and `/api/dashboard/inventory` carry `calibration_state` (`ok`/`due_soon`/`due`/`overdue`/null), `calibration_days_left`, and `calibration_warning`, and borrow responses / `device_action` SSE events include `calibration_state` and `calibration_warning` (also recorded in `TransactionLog.notes` for due/overdue borrows). Borrow/transfer return a `LoanOutcome` (`BorrowResult`) with `calibration_state` and `calibration_warning`. Reference date comes from `smart_locker/services/time_sync.py` (`today_local()`).
- **Offline clock sync:** `smart_locker/services/time_sync.py` + `POST /api/system/time-sync`. Opening `/dashboard` on any PC/phone (and every 15 minutes / on tab visibility) sends `epoch_ms` (`2025-01-01..2100-01-01`); drifts `> 5 s` update the Pi's OS clock via `sudo -n /usr/bin/date -u -s @<epoch>` (sudoers `/usr/bin/date -u -s @[0-9]*` via `apply-sudoers.sh`) or fall back to an in-memory offset on non-root/dev hosts, keeping calibration math, `TransactionLog.timestamp`, and sync/write-back timestamps accurate after power-offs without RTC hardware. A fallback offset is not permanent: while it is non-zero and the raw OS drift exceeds 5 s, each later sync retries `sudo date` and clears the offset on success (no restart after `apply-sudoers.sh`), while a failed retry keeps the offset and reports `synced: false` (no SSE/dashboard refresh loop). The route is public but bounded (ADR 0008): a non-loopback caller cannot rewind below the **audit floor** — the newest **trustworthy** `TransactionLog.timestamp`, meaning rows no newer than the current effective clock (`TransactionRepository.get_newest_timestamp(..., not_after=now+5)`) — snapshotted before the last accepted forward LAN jump, or read live when no jump is outstanding (403; 503 when an unreadable floor is needed). Non-ratcheting comes from three pieces plus a baseline nudge: the pre-jump snapshot stops rows stamped during a bad window from becoming that jump's floor; the `not_after` cutoff ignores rows newer than the current effective clock wherever the floor is read; and the snapshot is retired only by a **genuine correction** — a sync landing back at the pre-jump clock plus elapsed monotonic time (`should_retire_lan_forward_floor`) — so a partial rewind (2099 → 2098, negative drift but still decades fast) keeps the guard armed and the live cutoff is never exposed to rows stamped in that leftover window. The cutoff alone cannot cover a partial rewind: rows at 2098 are older than the 2098 clock, so they pass it. Because `fake-hwclock` restores the clock saved at shutdown, a normal post-boot catch-up leaves the baseline behind real time by the whole power-off duration, so any applied sync within one hour of the clock (`LAN_REANCHOR_MAX_SKEW_SECONDS`; ordinary PC/handset skew) on a chain opened within six hours of boot (`LAN_CATCH_UP_BOOT_WINDOW_SECONDS`) moves the *baseline only* via `maybe_reanchor_lan_forward_floor`; the floor stays the pre-power-off snapshot until a rewind lands at or below that baseline and retires the chain, and that rewind may be the backdate itself. By arrival order: a PC two minutes slow re-anchors and stays open (the backdate's own rewind then retires it, 200); forward-only corrections (one fast PC, or a Pi crystal slower than the PCs) re-anchor on every poll and never retire, so the backdate lands below the baseline and retires it (200); truthful dead-band polls are `synced: false` no-ops that never re-anchor, and the backdate does not retire the chain either (200, so such a site keeps it open until a later rewind); only a fast PC followed by a truthful PC retires it before the backdate (403). A chain opened later in the run is never re-anchored (its baseline was not short by an outage, so it is a bad push), and even an eligible chain is refused when the clock is more than 30 days past its floor (`LAN_CATCH_UP_MAX_OUTAGE_SECONDS`), so a wrong future clock cannot be walked down an hour at a time and retired while still decades fast. No poll raises the floor to the newest row at or before the jumped clock or retires the chain instead: inside the boot window a `+10 d` push is indistinguishable from a catch-up, and one tap makes its mis-stamped row the newest row at or before the jumped clock, so that rule would refuse every truthful correction afterwards (permanent pin); the same reasoning rejects remembering the pre-rewind clock as the next cutoff, because a `+10 min` push sits inside the plausible band and would hand the next snapshot a mis-stamped floor that then refuses a legitimate PC five minutes slow. An accepted backdate is **not** transient either: the clock returns on the next truthful poll, but that poll is a forward jump whose snapshot cutoff is the backdated clock, so every row written since boot is dropped from the floor again and a second backdate is accepted — the backdate / truthful-poll loop repeats and post-boot rows stay backdatable until `sudo systemctl restart smart-locker` runs with the clock back at real time (a fresh process has no chain, so the floor is read live at the real clock and the next backdate is 403). Past six hours of uptime that new chain cannot be re-anchored, so no arrival order drains it. Each truthful sync therefore returns 200 and pulls the clock back, while real pre-push history stays protected. Forward syncs never 503 on an unreadable audit trail; the guard decision and the applied jump are serialized by an API-level lock so a concurrent rewind cannot drop a snapshot mid-request. Residuals needing SSH `sudo date -s` (the kiosk `app.js` never calls the endpoint): bad-window rows stay in the ledger as future-dated entries until real time passes them, a service restart while the clock is still ahead loses the in-memory snapshot, a LAN where every browser is wrong never self-corrects, two browsers driving different wrong future clocks can keep a chain alive, and while a post-power-off catch-up chain is open (before the re-anchor, or on a site where corrections are forward-only or stay in the dead band) the LAN floor is still the pre-power-off snapshot, so a rewind landing above it (a phone dated yesterday) is accepted rather than refused; once such a backdate is accepted the loop above keeps post-boot rows backdatable until the service is restarted with the clock back at real time. A refused LAN sync is reported in the dashboard console plus the header label tooltip, with validation details flattened rather than printed as `[object Object]`.
- **Excel download** is an on-demand in-memory admin action; no export workbook is written to a configured path.
- **Photos:** filename stem = device **model**. `scripts/update_device.py --auto` matches **PM number** — different scheme.
- **Pi updates:** `python -m scripts.package_update` (optional `--dest E:\` or `--with-deps`; `python -m scripts.copy_update` is kept as a compatible alias) builds gitignored `smart_locker_update.zip` with `LF`-normalized `deploy/` scripts and no `.env`/`*.db*`/`smart_locker/frontend/images/*`. Hidden-admin **Software Update** (`deploy/install/update.sh`) discovers `smart_locker_update.zip` (or legacy `locker-updates/`) across mounted USB (`/media/*/*`, `/mnt/usb*`), unmounted USB (`/dev/sd[a-z][0-9]`), the mounted CIFS share (`/mnt/locker` or `dirname(SMART_LOCKER_SOURCE_EXCEL_PATH)`), or `$APP_DIR`, unpacks and syncs updated code, safely appends any new `SMART_LOCKER_*` keys from `.env.example` into `.env`, runs `scripts.migrate_db`, restarts `smart-locker.service`, verifies `/api/health`, and auto-rolls back on failure. Git reset is not a full update.
- **Kiosk keyring:** the desktop auto-login never unlocks `login.keyring`, so `deploy/kiosk/start-kiosk.sh`
  unsets `GNOME_KEYRING_CONTROL`/`GNOME_KEYRING_PID`, exports `GNOME_KEYRING_CONTROL=""`, deletes
  `$HOME/.local/share/keyrings/*.keyring` (+ `default`), writes `gnome-keyring-{pkcs11,secrets,ssh}.desktop`
  overrides with `Hidden=true` / `X-GNOME-Autostart-enabled=false`, and starts Chromium with
  `--password-store=basic --use-mock-keychain --disable-encryption` — otherwise an "Unlock Login Keyring"
  dialog covers the kiosk. `install.sh` (fresh) and `update.sh` (in-place, best-effort after the health gate,
  never rolls back) write the same overrides and clear stale keyrings — as the service account via `sudo -u`,
  never as root (the home directory is user-owned; a planted symlink must not redirect a privileged write), and
  every destination is skipped when it is a symlink. The first in-place update that ships this still runs the
  old `update.sh` inode, so that Pi is fixed by `start-kiosk.sh` at its next graphical login; `update.sh`
  refreshes the overrides from the next update onward.
- **Hidden admin:** idle screen, tap the **clock 5× within 8 s**. **Register User** returns to idle after enroll (next work-card tap logs in). **Register Device** is PM + slot + NFC (slots may be shared) (catalog from Excel; Sync never inserts). List shows **name + PM**; tagged rows say **Replace tag**. CLI bind: `python -m scripts.enroll_device_tag --pm PM-001`. **Stop system** closes Chromium, then stops the service (sudoers `systemctl stop`); **Shut down** is `systemctl poweroff` (needs `/etc/sudoers.d/smart-locker` via `apply-sudoers.sh`). Dashboard (`http://<pi>:8000/dashboard`): all `/api/dashboard/*` endpoints are public — Inventory (live Excel), Locker (SQLite; Tagged / No tag), owner POST, slot moves, bind/unbind, user rename, and users/tx/owners reads. The same 5-tap on the dashboard clock opens users (per-row **Rename**, **Role**, **Bind card**, **Deactivate**/**Reactivate**, and permanent **Delete**), last 500 transactions, unbind / arm-bind — it is not authorization. Share launcher: `SMART_LOCKER_PUBLIC_URL` + `SMART_LOCKER_DASHBOARD_SHARE_PATH` writes `dashboard.url`. Health: `/api/health`.
- **Entry / layout:** `smart_locker/app.py`, `config/`, `scripts/`, `deploy/`, `tests/`, `GUIDE.md`. Frontend: `smart_locker/frontend/`.
- **Logging:** `config/logging_config.py` → `logs/smart_locker.log` (5 MB × 5) + stdout INFO.
- **Style:** every Python/JS/CSS/HTML file has a `File:` / `Description:` / `Project:` / `Notes:` header. Python: Google docstrings. JS: JSDoc.
