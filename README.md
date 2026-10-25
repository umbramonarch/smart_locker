# Smart Locker System

Equipment borrowing/returning system using NFC work cards. Users tap their card on an ACR1252U NFC reader to authenticate, then borrow or return devices on a touch-display kiosk UI. All transactions are logged in a SQLite database. Card UIDs are encrypted (AES-256-GCM) and looked up by HMAC-SHA256 — only admins can view raw card UIDs.

## Status

**usable / shipped** — tagged `v0.2.0` (2026-08-28). Work on `main` after that tag is **Unreleased** (see `CHANGELOG.md`). Merging to `main` is not a release; tag `vX.Y.Z` only when shipping.

## Documentation Map

| Guide | What It Covers |
|---|---|
| **[`GUIDE.md`](GUIDE.md)** | Step-by-step operator & Raspberry Pi appliance manual (installation, `.env`, USB `.zip` updates, troubleshooting). |
| **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** | Technical architecture reference (8-layer import map, SQLite/Excel sync model, NFC/SSE flows, static analysis suite). |
| **[`PROJECT-NOTES.md`](PROJECT-NOTES.md)** | Project guardrails (`Do` / `Don't`), hardware risk rules, and core domain contracts. |
| **[`AGENTS.md`](AGENTS.md)** | Quick command and convention guide for developers and AI coding agents. |
| **[`docs/adr/`](docs/adr/)** | Architecture Decision Records (`0001`–`0009`). |
| **[`docs/plans/`](docs/plans/README.md)** | Implementation plans (completed plans `01`–`12` archived in `docs/plans/archive/`). |
| **[`CHANGELOG.md`](CHANGELOG.md)** | User-visible release history. |

## Requirements

- **Raspberry Pi 4** (2 GB+), 64-bit Raspberry Pi OS — production target. (Also runs on
  Windows/macOS for development.)
- A running **PC/SC** service: `pcscd` on Linux/Pi, the **Smart Card** service on Windows
- ACR1252U NFC reader (USB)
- Python **3.11+** on Windows/dev (floor); **Python 3.13 / cp313** on Raspberry Pi OS trixie (production pin, `.python-version`)
- NFC cards (MIFARE Classic, Ultralight, NTAG, DESFire — any card type with a UID)
- For the appliance: a touch display, and a CIFS/SMB file share for the device Excel.
  No internet is needed at runtime. See **GUIDE.md** and **`deploy/`**.

## Git workflow

`main` is the releasable branch. Never commit product work directly on `main`. Every change
goes through a **short-lived branch** and a merge request. Delete the branch after merge.

Work branches (cut from `main`): `feature/`, `fix/`, `refactor/`, `docs/`, `chore/`,
`hotfix/`, `spike/`.

- **Tags** `vX.Y.Z` on the commit you actually shipped.
- **`hotfix/*`** from that tag (or from `main` if that tag *is* `main`). Minimal MR into
  `main` (and into `release/x.y` if that line is still supported), then tag a new patch.
- **`release/x.y`** only when vX.Y is in the field and you still need patches there while
  `main` has moved. Merge hotfix into `main` **and** into the living `release/x.y` if both
  exist.

Pytest is the merge gate for `main`. Run it on the work branch before opening the MR. CI (`.github/workflows/ci.yml`) runs `ruff check .`, `mypy`, and `python -m pytest tests/ -v` on Python 3.11 and 3.13.

## Project Structure

```
smart_locker/
├── .devcontainer/               # VS Code Devcontainer configuration
├── config/
│   ├── settings.py              # Central config & dynamic env getters (DB path, reader, timeouts, borrow/slot limits, Excel/photo paths)
│   └── logging_config.py        # Rotating file + console logging
├── smart_locker/
│   ├── app.py                   # Entry point: FastAPI + uvicorn web server + background NFC listener
│   ├── api/
│   │   ├── routes.py            # Aggregator router + backward-compatible re-exports
│   │   ├── schemas.py           # Pydantic request/response models (dynamic slot bounds)
│   │   ├── deps.py              # Shared FastAPI dependencies (get_db, require_session, SSE helpers)
│   │   ├── kiosk_routes.py      # Touch kiosk endpoints (session, devices, borrow/return, SSE)
│   │   ├── admin_routes.py      # Kiosk 5-tap admin endpoints (sync, register, tag bind, system control)
│   │   ├── dashboard_routes.py  # Network dashboard endpoints (inventory, locker, owner edit, users, transactions)
│   │   ├── system_routes.py     # System endpoints (/dashboard, /api/config, /api/health, /api/dev/*)
│   │   ├── server.py            # FastAPI app factory + static file serving
│   │   └── app_context.py       # Shared app state (session manager, SSE queue, pending registration)
│   ├── frontend/
│   │   ├── index.html           # Kiosk UI — 6 screens + overlays
│   │   ├── style.css            # kiosk theme (#009641 on #181d24)
│   │   ├── app.js               # Kiosk state machine, API calls, NFC-driven navigation
│   │   ├── dashboard.html       # Network dashboard: tabs + 5-tap UI overlay
│   │   ├── dashboard.css        # Dashboard styling (kiosk colours, desktop cursor)
│   │   ├── dashboard.js         # Tabs, Excel/SQLite fetch, Display poll, owner edit, 5-tap overlay
│   │   └── images/              # Device photos + hero background
│   ├── nfc/                     # NFC reader interface (pyscard + APDU)
│   │   ├── apdu.py              # APDU command definitions + response parsing
│   │   ├── card_observer.py     # Card insert/remove detection
│   │   ├── reader_observer.py   # Reader connect/disconnect detection
│   │   ├── reader.py            # High-level NFCReader class
│   │   └── exceptions.py        # NFC-specific exceptions
│   ├── auth/
│   │   ├── authenticator.py     # Card UID → user lookup via HMAC
│   │   ├── session_manager.py   # Single-user session lifecycle + inactivity timeout
│   │   └── tap_router.py        # Classify UID (work card / device tag / unknown); auto-intent
│   ├── domain/
│   │   ├── identifiers.py       # Pure PM identifier normalization and matching keys
│   │   └── dates.py             # Pure date and calibration due-date parsing
│   ├── security/
│   │   ├── encryption.py        # AES-256-GCM encrypt/decrypt
│   │   ├── hashing.py           # HMAC-SHA256 for card UID fingerprinting
│   │   └── key_manager.py       # Key loading from environment
│   ├── database/
│   │   ├── models.py            # ORM models: User, Registrant, Device, TransactionLog
│   │   ├── engine.py            # SQLAlchemy engine + session factory
│   │   └── repositories.py      # CRUD: User / Registrant / Device / Transaction repositories
│   ├── services/
│   │   ├── locker_service.py    # Borrow/return/transfer rules (per-user limit, admin overrides)
│   │   ├── device_registration.py # Catalog device registration into locker slots + write-back scheduling
│   │   ├── calibration.py       # Calibration status calculation and warning messages
│   │   ├── owner_edit.py        # Dashboard Inventory owner change (Excel; not locker PMs)
│   │   ├── user_service.py      # User enrollment, role/rename/deactivation, public/admin views
│   │   └── appliance.py         # Appliance update, service stop, and shutdown orchestration
│   └── sync/
│       ├── excel_sync.py        # On-demand in-memory Excel download (Devices / Transactions / Users)
│       ├── source_import.py     # Catalog refresh for locker PMs (no insert, English headers)
│       ├── location_writeback.py    # Pi → Excel: Location by PM only
│       ├── inventory_reader.py  # Dashboard Inventory tab: live Excel, not SQLite
│       ├── dashboard_launcher.py # Share HTML + .url redirect to live /dashboard
│       ├── scheduler.py         # Source import + write-back: startup + 5-minute poll (+ local FS watch)
│       ├── photo_watcher.py     # Auto-assign device photos by model number
│       └── fs_utils.py          # Detect network (CIFS/NFS) paths so watchers skip unreliable inotify
├── deploy/                      # Raspberry Pi provisioning: systemd, CIFS mount, kiosk, offline install
│   ├── install/                 # install.sh (one-shot setup) + build-wheelhouse.sh (offline wheels)
│   ├── systemd/                 # smart-locker.service (backend autostart)
│   ├── kiosk/                   # start-kiosk.sh + autostart .desktop (Chromium fullscreen)
│   ├── mount/                   # CIFS fstab snippet + credentials template
│   ├── system-packages/         # Offline .deb packages (pyscard — no aarch64 PyPI wheel)
│   └── .env.pi.example          # Pi environment template (share paths pre-filled)
├── scripts/
│   ├── bootstrap_dev.py         # Single-command local dev bootstrap (keys, .env, DB, sample devices & cards)
│   ├── generate_key.py          # Generate AES-256 + HMAC-SHA256 keys for .env
│   ├── init_db.py               # Create database tables
│   ├── migrate_db.py            # Add columns/tables to an existing DB (run after schema changes)
│   ├── enroll_card.py           # Enroll a new NFC card user (reader tap, or --uid HEX for no hardware)
│   ├── enroll_device_tag.py     # Bind an NFC sticker to an existing device (--pm, optional --uid / --force)
│   ├── import_devices.py        # Catalog refresh from Excel (English headers / aliases)
│   ├── update_device.py         # Update device fields / match photos by PM number
│   ├── sync_source.py           # Manually trigger source Excel import
│   ├── export_openapi.py        # Export FastAPI OpenAPI schema to docs/openapi.json
│   ├── package_update.py        # Build smart_locker_update.zip and copy onto a USB stick or share
│   ├── copy_update.py           # Compatible alias for package_update.py (plus --legacy-tree)
│   └── lint_repo.py             # Cross-stack static analyzer (8-layer imports, headers, DOM/CSS, OpenAPI/SSE, LF)
├── tests/                       # hardware-free pytest suite
├── docs/ARCHITECTURE.md         # technical architecture & data-flow reference
├── docs/adr/                    # architecture decision records (0001-0009)
├── docs/plans/                  # active plans + archive/ of completed plans 01-12
├── docs/openapi.json            # generated OpenAPI 3.1 specification
├── .github/                     # Issue/PR templates, Dependabot, CODEOWNERS + pytest/ruff/mypy CI
├── requirements.txt             # pinned runtime + test dependencies
├── requirements-dev.txt         # pinned linting, type-checking, coverage, pre-commit tools
├── .env.example
├── CHANGELOG.md
├── LICENSE
├── PROJECT-NOTES.md                    # project rules
├── GUIDE.md                     # Step-by-step setup and usage guide
└── README.md
```

## Build Status

| Layer | Status | Notes |
|---|---|---|
| NFC reader (pyscard) | ✅ Done | Card insert/remove, UID reading, retry logic |
| Authentication | ✅ Done | HMAC lookup, single-user session lifecycle |
| Security (AES/HMAC) | ✅ Done | AES-256-GCM encryption, two-key management |
| Database & ORM | ✅ Done | SQLAlchemy models, repositories, extended device schema |
| Business logic | ✅ Done | Borrow/return rules, admin overrides, per-user borrow limit |
| FastAPI REST API | ✅ Done | Session, device, registration, admin, dashboard endpoints + SSE |
| Self-registration | ✅ Done | Approved-name list + NFC tap; admin manual registration |
| Excel export | ✅ Done | On-demand `.xlsx` (Devices + Transactions + Users) — replaces old auto-sync |
| Source import | ✅ Done | Startup + 5-minute poll + file-watch on local FS; catalog-only, no insert |
| Location write-back | ✅ Done | Pi writes Location by PM (`Locker` / borrower); locked file skipped |
| Device import | ✅ Done | English Excel headers and aliases, PM-based catalog update, no auto locker insert |
| Photo import | ✅ Done | By PM number (`update_device`) or by model (photo watcher) |
| Web dashboard | ✅ Done | `/dashboard` — all endpoints public; 5-tap clock opens the overlay |
| Frontend UI | ✅ Done | 6-screen kiosk UI + overlays + custom on-screen keyboard |
| Unit tests | ✅ Done | 772 tests, hardware-free (unit, repository/service, API, fake-reader E2E, and AST/frontend static analysis suite) |
| NFC device tags | ✅ Done | Same ACR1252U; `devices.tag_hmac`; two-step Return → Borrow flow |
| Calibration alerts | ✅ Done | Due-soon badges (`SMART_LOCKER_CALIBRATION_WARN_DAYS`) + prominent borrow warning banners on due/overdue units |
| Kiosk deployment | ✅ Done | Raspberry Pi appliance: systemd service, CIFS mount, Chromium kiosk, single-zip offline update (`deploy/`) |

## Quick Start

**Raspberry Pi appliance (production):** copy the repo onto the Pi, then
`sudo bash deploy/install/install.sh` sets up packages, the venv, the NFC daemon, the systemd
service, the CIFS mount, and the Chromium kiosk. Full walkthrough in **GUIDE.md**;
artifact reference in **`deploy/README.md`**.

**Development (single-command setup):**

```bash
# 1. Create a virtualenv and install dependencies
python -m venv venv && source venv/bin/activate   # Windows: .\venv\Scripts\Activate
pip install -r requirements.txt -r requirements-dev.txt

# 2. Bootstrap everything in one command (.env, keys, DB, sample devices & fake NFC cards)
python -m scripts.bootstrap_dev

# 3. Run the system (web UI on http://localhost:8000)
python -m smart_locker.app
```

Alternatively, open the repository in VS Code and choose **Reopen in Container** (`.devcontainer/`) for an automated, containerized dev environment with all dependencies and bootstrap pre-configured.

**Manual Development Setup (any OS):**

```bash
# 1. Create a virtualenv and install dependencies
python -m venv venv && source venv/bin/activate   # Windows: .\venv\Scripts\Activate
pip install -r requirements.txt

# 2. Generate encryption keys
python -m scripts.generate_key

# 3. Create .env from the template, then paste the generated keys into it
cp .env.example .env                               # Windows: Copy-Item .env.example .env

# 4. Initialize the database
python -m scripts.init_db

# 5. Enroll an admin card
#    With an ACR1252U reader connected — tap the card when prompted:
python -m scripts.enroll_card --name "Your Name" --role admin
#    No hardware? Supply the UID directly (hex) — no reader needed:
python -m scripts.enroll_card --name "Your Name" --role admin --uid AABBCCDD

# 6. Run the system (web UI on http://localhost:8000)
python -m smart_locker.app
```

See **GUIDE.md** for detailed step-by-step instructions.

## System Architecture

git renders this mermaid flowchart (three tiers: clients, FastAPI, then SQLite / NFC / Excel).

```mermaid
flowchart TB
    subgraph client["Client"]
        kiosk["Touch Display — Chromium kiosk<br/>frontend/, index.html, app.js<br/>6 screens, green theme"]
        dash["Any browser — Dashboard /dashboard<br/>tabs, 5-tap reveal, public catalog GET"]
    end

    subgraph application["Application"]
        api["FastAPI — smart_locker/app.py, api/routes.py<br/>/api/session, /api/devices, borrow/return<br/>/api/register, /api/admin/*, /api/dashboard/*, /api/events"]
    end

    subgraph hardware["Data and hardware"]
        sqlite["SQLite + ORM<br/>users, devices, registrants, transaction_logs"]
        nfc["NFC ACR1252U<br/>background listener<br/>tap, HMAC, auth"]
        excel["Excel sync<br/>catalog import, Location write-back<br/>on-demand export"]
    end

    kiosk -->|"REST fetch + SSE NFC/session"| api
    dash -->|"REST"| api
    api --> sqlite
    api --> nfc
    api --> excel

    classDef clientFill fill:#e8f4fc,stroke:#4a7a9c,color:#1b2a38
    classDef appFill fill:#e8f5e9,stroke:#4a8f54,color:#1b2a38
    classDef dataFill fill:#f6f1e7,stroke:#8a7348,color:#1b2a38
    class kiosk,dash clientFill
    class api appFill
    class sqlite,nfc,excel dataFill
```

## Touch Display UI

The system runs as a kiosk: FastAPI serves the frontend as static files in a fullscreen Chromium browser. The NFC reader listens in the background; card taps push an event to the browser via Server-Sent Events (SSE), which drives the authentication and registration flows.

**Session model — tap-and-go:** the **work card** is tapped briefly to authenticate (not left on the reader). After login, tap an **NFC sticker on the device** (same reader) to borrow or return, or pick the unit on screen. A **borrowed** sticker can also be returned from the idle screen without a work card (large "Put in slot N" overlay). Sessions end via the "End Session" button, the inactivity timeout, or a **work-card** tap (a device tag does not log you out).

**Screens (6 + overlays):**

1. **Idle** — animated NFC ring, "Tap your card to begin", marquee ticker, live clock, "Register your card" entry; borrowed stickers return here
2. **Register** — self-service: search/select your approved name → tap card → success/error
3. **Auth failed** — red flash, "Card not recognized", auto-dismisses
4. **Main menu** — welcome + **Tap the device**; **Locker** (what's in · what's out) and **Return** (*or pick on screen*); End Session
5. **Locker** — availability overlay; IN / OUT / YOURS / MAINT; PM number on each card; screen-pick borrow still works
6. **Return** — device grid with PM on each card; the user's borrowed items highlighted

Overlays: **device detail** (photo, PM, type, serial, confirm), **return slot** (put in slot N), **inactivity** countdown, and a **hidden admin panel** (5× tap on the clock) with Locker/Return/Sync/Register User/**Register Device**/Export/**Stop system**/**Shut down**/End-Session shortcuts. Register Device uses **Replace tag** when a sticker is already bound.

**Theme:** green (`#009641`) on dark charcoal (`#181d24`).

## Web Dashboard

A dashboard is served at **`/dashboard`**. All `/api/dashboard/*` endpoints are public — catalog GETs, owner POST, bind/unbind, user rename, and the users/transactions/owners reads. The overlay is a client UI reveal, not authorization.
Three tabs:

- **Inventory** — live `device-list.xlsx` (full catalog). Search and sort. Click owner to change it (confirm) for PMs that are **not** in the locker (locker PM rows are read-only here). Share down shows an error here only.
- **Locker** — SQLite devices registered into a slot (status, borrower, slot, Tagged / No tag — read-only on the main tab; slot and borrower are editable in the 5-tap Admin overlay or Kiosk Admin).
- **Display** — what the kiosk is showing right now, plus the signed-in user. View only.

Tap the header clock **5× within 8 s** (same gesture as the kiosk) to reveal registered users (**Rename**, **Role**, **Deactivate** / **Reactivate**, and **Delete**), the last 500 transactions (**PM Number** column + live search filter), and Locker Devices (**Unbind**, **Slot**, **Owner** with **Return to Locker (Available)**, and **Delete Device**). Card and NFC sticker binding are performed at the touch-screen kiosk (**Register User** / self-service **Register your card** and **Register Device**); the dashboard does not start a kiosk admin session.

Colleagues can double-click `dashboard.url` on the locker share if the Pi is configured with `SMART_LOCKER_PUBLIC_URL` and `SMART_LOCKER_DASHBOARD_SHARE_PATH` (startup writes that file). The live page is still `GET /dashboard`.

Colours match the kiosk (`#181d24` / `#009641`); this is a normal desktop page (cursor, select, scroll). Use **Export to Excel** from the kiosk admin panel for a downloadable snapshot (Devices sheet has Tagged Yes/No, never the HMAC).

## Self-Registration

New users can enroll their own card without an admin at the kiosk:

1. On the idle screen, tap **"Register your card"**.
2. Search and select your name from the approved list (`GET /api/registrants`). Approved names come from the **Location** column during source Excel import (stored in the `registrants` table). A later import removes names that have left Location.
3. Submit (`POST /api/register`). If your name isn't on the list, registration is refused ("Contact an admin").
4. Tap your NFC card within the registration window (default 60s) — the card is enrolled under your approved name.

Admins can also register anyone manually from the hidden admin panel (`POST /api/admin/register`), bypassing the approved-name check. After enroll the kiosk returns to idle; the next work-card tap logs that user in.

## Security Design

- **Two separate 32-byte keys**: one for AES-256-GCM encryption, one for HMAC-SHA256.
- **HMAC for database lookup**: a deterministic digest allows indexed O(1) card lookups without decrypting every row.
- **AES-GCM for storage**: random nonce per encryption — the same UID produces different ciphertext each time.
- **Admin-only decryption**: only admin users can view raw card UIDs.
- **UID never logged**: card UIDs are never written to log files — events are logged as "Card inserted on \<reader\>" with no UID. UIDs are masked even in enrollment output (e.g. `04**********80`).

## Device Photos

Two ways to attach device photos (both copy into `smart_locker/frontend/images/` and update the device's `image_path`):

```bash
# By PM number (manual / batch / auto) — primary CLI:
python -m scripts.update_device --list                       # list devices + image status
python -m scripts.update_device --pm PM-042 --image scope.jpg --description "4-ch 500MHz scope"
python -m scripts.update_device --auto                        # auto-match PM-001.jpg, PM-002.png, …
python -m scripts.update_device --batch updates.txt           # batch from file
```

A background **photo watcher** also auto-assigns photos by **device model**: drop an image named exactly after the model (e.g. `87V.jpg` matches every model "87V" device) into the folder set by `SMART_LOCKER_PHOTO_INPUT_PATH`. The watcher is disabled when that variable is empty.

## NFC Device Tags

Cheap NFC stickers on locker devices use the same ACR1252U as work cards (no USB barcode scanner).

- **Storage:** `devices.tag_hmac` (HMAC-SHA256 of the sticker UID, same key as work cards). The raw UID is never stored or logged.
- **Flow:** tap work card → tap sticker (or pick on screen). Auto-intent is a two-step Return → Borrow flow: borrow if available; if the unit is borrowed by anyone, the first tap returns it (the original borrower is credited and `performed_by` records the tapping user) and the next tap borrows it under the logged-in user. Session stays open for several devices. A work-card tap still logs out.
- **Register Device** (hidden admin panel): **PM + slot + NFC** (slots may be shared). Catalog comes from Excel. Sync never inserts locker rows. The list shows **name + PM**. CLI bind: `python -m scripts.enroll_device_tag --pm PM-001` (or `--uid HEX`).
- Excel barcode is unused leftover; re-import does **not** overwrite `tag_hmac`, locker status, or the current borrower.
- After borrow/return (and after Register Device / Sync), the Pi writes **only** Location in the catalog workbook (`SMART_LOCKER_IN_LOCKER_TOKEN` in the locker, borrower name when out). Catalog columns stay. A locked workbook is skipped, not a kiosk crash. Extra Excel header names: `SMART_LOCKER_ID_HEADERS` / `SMART_LOCKER_LOCATION_HEADERS`. On-screen noun: `SMART_LOCKER_ASSET_LABEL`.

## Running Tests

```bash
ruff check .
mypy --config-file mypy.ini smart_locker config scripts
python -m scripts.lint_repo
python -m pytest tests/ -v
```

All tests run without NFC hardware (in-memory SQLite, no reader needed).

`scripts/lint_repo.py` and `tests/test_architecture.py` enforce 8-layer import boundaries across `smart_locker/`, verify zero raw SQLAlchemy `select(...)` queries in API route modules, validate file headers, check frontend HTML/JS DOM ID and CSS custom property integrity, verify frontend `/api/...` routes against `docs/openapi.json`, and check Unix `LF` line endings across `deploy/`.

## Work method

House playbook: `D:\projects\guide`. Work types start at `00-start-here.md`. This repo's project notes are in `PROJECT-NOTES.md`. Step-by-step Pi setup and operation stay in **GUIDE.md**.

## License

MIT. See `LICENSE`.
