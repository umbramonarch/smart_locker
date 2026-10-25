# PROJECT-NOTES.md

## Project Summary

- **Name:** `smart_locker`
- **Purpose:** Offline Raspberry Pi 4 touch-kiosk and LAN dashboard for borrowing/returning equipment using an ACR1252U NFC reader (work cards + device stickers), local SQLite (`smart_locker.db`), and a CIFS/SMB Excel master catalog (`/mnt/locker/device-list.xlsx`).
- **Stack:** Python 3.11+ (dev floor) / Python 3.13 (`cp313`, Raspberry Pi OS Trixie production pin) with FastAPI, SQLAlchemy 2.0, `pyscard`, `openpyxl`, and zero-build vanilla HTML/CSS/JS (`smart_locker/frontend/`).
- **Deep Architecture & Data-Flow Reference:** See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) and [`docs/adr/`](docs/adr/).
- **Operator & Pi Provisioning Guide:** See [`GUIDE.md`](GUIDE.md).

## Build, Lint, and Test Commands

```bash
python -m venv venv
.\venv\Scripts\Activate                           # Linux/Pi: source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

python -m scripts.bootstrap_dev                   # Idempotent dev setup (.env, keys, DB, sample devices & fake NFC cards)
python -m smart_locker.app                        # Start Kiosk (http://localhost:8000) & Dashboard (/dashboard)

ruff check .                                      # Ruff lint, security (S), bugbear (B), refurb (FURB), unused imports
mypy --config-file mypy.ini smart_locker config scripts  # Strict static type check across all production/script modules
python -m scripts.lint_repo                       # 8-layer boundaries, headers, DOM IDs, CSS vars, OpenAPI/SSE, LF, .env/version/link/DRY checks
python -m pytest tests/ -v                        # 793 hardware-free unit, API, architecture, and E2E tests
```

## Hardware & Appliance Safety Rules

- **Target Hardware:** Raspberry Pi 4 (2 GB+, official 5 V / 3 A PSU) + ACR1252U USB NFC reader + Riverdi 10.1" HDMI/USB touch panel (powered by its own 7–14 V PSU).
- **Local Storage Only for SQLite & Secrets:** Keep `.env`, `smart_locker.db`, `last_sync.json`, and `pending_cleared_pms.json` on the Pi's local SD card — **never** on the CIFS/SMB mount (SQLite WAL mode is unreliable over CIFS; see [ADR 0002](docs/adr/0002-sqlite-on-pi-not-cifs.md)).
- **No Production Fake Reader:** Never set `SMART_LOCKER_FAKE_READER` on the Raspberry Pi.
- **Single Worker Only:** Always run Uvicorn with a single worker (`SessionManager`, SSE fan-out queues, and the NFC reader bridge live in-process; see [ADR 0009](docs/adr/0009-single-uvicorn-worker.md)).

## Do

- Work on a short-lived branch from `main` (`feature/`, `fix/`, `refactor/`, `docs/`, `chore/`, `hotfix/`, `spike/`), open a PR into `main`, and delete the branch after merge.
- Keep `deploy/*.sh`, `*.service`, `*.desktop`, `*.snippet`, and `deploy/.env.pi.example` strictly Unix `LF` (`.gitattributes` + enforced by `python -m scripts.lint_repo`).
- Include a top-of-file header block (`File:`, `Description:`, `Project:`, `Notes:`) in every `.py`, `.js`, `.css`, and `.html` file.
- Regenerate `docs/openapi.json` via `python -m scripts.export_openapi` whenever API routes, schemas, or route docstrings change.
- Log card events as `"Card inserted on <reader>"` and sticker taps as `"Device tag on <reader>"` — never log or return raw NFC UIDs.

## Don't

- Don't commit directly to `main`.
- Don't import `sqlalchemy.select` in `smart_locker/api/*_routes.py` — delegate queries to `smart_locker/database/repositories.py`.
- Don't violate the 8-layer package boundaries enforced in `scripts/lint_repo.py`.
- Don't use `watchdog` `PollingObserver` on CIFS paths — `scheduler.py` polls CIFS workbooks on a timer (`SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES`) because CIFS does not emit remote `inotify` events.
- Don't `source` `.env` as shell code in root scripts (`update.sh` safely parses `KEY=VALUE` lines).

## Core Domain Contracts (Quick Reference)

- **Excel Import (`smart_locker/sync/source_import.py`):** Refreshes catalog metadata (`name`, `device_type`, `serial_number`, `manufacturer`, `model`, `calibration_due`) for PMs already in SQLite and syncs person names from `Location` into `registrants`. Never inserts locker rows and never overwrites `locker_slot`, `tag_hmac`, `status`, `current_borrower_id`, `image_path`, or `description`.
- **Excel Write-Back (`smart_locker/sync/location_writeback.py`):** SQLite is the source of truth for locker devices. After borrow/return, Register Device, device deletion, locker owner edits, and source import, the Pi writes **only** the `Location` cell by PM (`SMART_LOCKER_IN_LOCKER_TOKEN` when available, borrower's display name when borrowed, or `""` when an available device is deleted).
- **Two-Step Return -> Borrow NFC Flow (`smart_locker/auth/tap_router.py`):** Tapping a borrowed device sticker while logged in returns it on the 1st tap (crediting the original borrower and recording `performed_by`) and borrows it under the logged-in user on the 2nd tap. Tapping a borrowed sticker from the `idle` screen returns it without a work card.
- **Cardless ("Pending Card") Users & Snapshot Audit Logs:** Assigning a locker device to a colleague without a card creates a cardless `User` (`uid_hmac=None`), claimed in-place when they later enroll a card at the kiosk. `TransactionLog` stores `user_name_snapshot`, `device_pm_snapshot`, and `device_name_snapshot` (`ON DELETE SET NULL`) so permanent user or device deletion never erases history.
- **Calibration Warnings (`smart_locker/services/calibration.py`):** Due-soon badge window defaults to `SMART_LOCKER_CALIBRATION_WARN_DAYS=14`. Due-today and overdue devices remain borrowable and display a prominent calibration warning banner on `#overlay-slot` and in `TransactionLog.notes`.
- **Offline Browser Clock Sync (`smart_locker/services/time_sync.py`, [ADR 0008](docs/adr/0008-dashboard-auth-model.md)):** `/dashboard` posts `epoch_ms` to `POST /api/system/time-sync`. Forward adjustments and bounded corrections update the Pi clock via `sudo -n /usr/bin/date -u -s @<epoch>` (or an in-memory offset on dev hosts) while refusing non-loopback rewinds behind the trustworthy `TransactionLog` audit floor (rows no newer than `now + 5 s`, snapshotted before the last forward jump and retired only on a genuine correction to the pre-jump baseline). A chain opened within 6 h of boot (`LAN_CATCH_UP_BOOT_WINDOW_SECONDS`) moves its *baseline only* on any applied sync within 1 h (`LAN_REANCHOR_MAX_SKEW_SECONDS`, refused if `> 30 d` past the floor via `LAN_CATCH_UP_MAX_OUTAGE_SECONDS`): by arrival order, a PC 2 min slow or forward-only polls keep the pre-power-off floor open so a backdate is accepted and retires the chain (200), truthful dead-band polls (`synced: false`) never re-anchor or retire (200), and only a fast PC followed by a truthful PC retires the chain before a backdate (403); an accepted backdate is followed by a truthful forward jump whose cutoff is the backdated clock, so the backdate / truthful-poll loop repeats until `sudo systemctl restart smart-locker` runs with the clock back at real time (no poll raises the floor or remembers the pre-rewind cutoff because a `+10 d` or `+10 min` bad push inside the boot window would adopt its own mis-stamped tap as the floor and permanently pin the clock).
- **Single-Zip Pi Software Updates (`scripts/package_update.py`, `deploy/install/update.sh`, [ADR 0007](docs/adr/0007-offline-pi-wheelhouse.md)):** Build `smart_locker_update.zip` on a laptop with `python -m scripts.package_update --dest <USB_OR_SHARE>`. On the Pi, **Software Update** discovers the zip across USB/share/app dir, verifies `VERSION`, backs up code + DB, syncs files, merges new `.env.example` keys into `.env`, runs `scripts.migrate_db`, restarts `smart-locker.service`, verifies `/api/health`, and auto-rolls back on failure.
- **Kiosk Keyring Suppression (`deploy/kiosk/start-kiosk.sh`):** Disables GNOME keyring autostart as the service user (`sudo -u`) and launches Chromium with `--password-store=basic --use-mock-keychain --disable-encryption` so an "Unlock Login Keyring" modal never covers the kiosk.
